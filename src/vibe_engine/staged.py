from __future__ import annotations

import os
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from .config import (
    BASELINE_NAME,
    CONFIG_NAME,
    PRESET_PREFIX,
    Config,
    ConfigError,
    _read_shared,
    load_config,
    shared_path,
)
from .files import git

SLOW_EXPORT_SECONDS = 2.0
NOTICE = "提交关卡检查的是暂存区的内容（包括 [[command]]）：未暂存的改动和未跟踪的文件不参与。"


@dataclass
class Exported:
    config: Config | None = None
    seconds: float = 0.0
    error: str | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def slow(self) -> bool:
        return self.seconds >= SLOW_EXPORT_SECONDS

    def notice(self) -> str:
        return NOTICE + (f"导出暂存区用了 {self.seconds:.1f} 秒；仓很大时提交会变慢，到那时再考虑只导出改动的文件。" if self.slow else "")


def needs_snapshot(root: Path) -> bool:
    inside = git(root, "rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0:
        if any((folder / ".git").exists() for folder in (root, *root.parents)):
            raise ConfigError("提交关卡无法读取 Git 工作区：" + inside.stderr.strip())
        return False
    if inside.stdout.strip() != "true":
        return False
    diff = git(root, "diff", "--quiet")
    if diff.returncode == 1:
        return True
    if diff.returncode != 0:
        raise ConfigError("提交关卡无法对比暂存区：" + diff.stderr.strip())
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "--", ":(top)")
    if untracked.returncode != 0:
        raise ConfigError("提交关卡无法列出未跟踪文件：" + untracked.stderr.strip())
    return bool(untracked.stdout.strip())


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
        if any(path.startswith(package + "/") for path in changed if path)
    )
    if not touched:
        return []
    names = "、".join(f"{package}（经 {links[package]}）" for package in touched[:5])
    more = f" 等共 {len(touched)} 个" if len(touched) > 5 else ""
    warning = (
        f"这次是部分暂存，而 {names}{more} 在 node_modules 里是指向工作区的链接：快照里的命令导入这些包，得到的是工作区的版本，"
        "不是要提交的版本。测试通过不能证明要提交的内容是对的。先把这些包的改动全部暂存，或提交前在干净的检出里再跑一遍。"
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
    if config is not None:
        return replace(load_config(root, reader=read_shared), root=inner.resolve(), staged_paths=paths)
    raise ConfigError("暂存区里没有 engine.toml，工作区里的也无法解析")


@contextmanager
def snapshot(root: Path, config: Config | None) -> Iterator[Exported]:
    found = Exported()
    if not needs_snapshot(root):
        yield found
        return
    top = git(root, "rev-parse", "--show-toplevel")
    top_path = top.stdout.strip()
    if top.returncode or not top_path:
        found.error = "无法定位 Git 工作区：" + top.stderr.strip()
        yield found
        return
    git_root = Path(top_path).resolve()
    root = root.resolve()
    listed = git(root, "ls-files", "-z", "--", ".")
    if listed.returncode:
        found.error = "无法读取暂存区文件清单：" + listed.stderr.strip()
        yield found
        return
    paths = tuple(sorted({name for name in listed.stdout.split("\0") if name}))
    folder = Path(tempfile.mkdtemp(prefix="vibe-engine-staged-"))
    started = time.monotonic()
    try:
        exported = git(git_root, "checkout-index", "--all", "--force", f"--prefix={folder}{os.sep}")
        if exported.returncode != 0:
            found.error = "无法导出暂存区：" + exported.stderr.strip()
            yield found
            return
        inner = folder / root.relative_to(git_root)
        inner.mkdir(parents=True, exist_ok=True)
        ledger = inner / BASELINE_NAME
        if not ledger.is_file() and (root / BASELINE_NAME).is_file():
            ledger.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / BASELINE_NAME, ledger)

        found.config = _snapshot_config(root, git_root, folder, inner, config, paths)
        _link_ignored(root, inner)
        found.warnings = workspace_warnings(root)
        found.seconds = time.monotonic() - started
        yield found
    finally:
        shutil.rmtree(folder, ignore_errors=True)
