from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path

from . import statefiles
from .config import BASELINE_NAME, CONFIG_NAME, ConfigError, load_config, repo_relative
from .files import git

BIG_FILE = 4 * 1024 * 1024
DELETED = "deleted"
GUARDED = (CONFIG_NAME, BASELINE_NAME)


def head(root: Path) -> str | None:
    finished = git(root, "rev-parse", "--verify", "--quiet", "HEAD")
    return finished.stdout.strip() if finished.returncode == 0 else None


def _submodule(path: Path) -> str:
    revision = head(path)
    status = git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if revision is None or status.returncode:
        return ""
    digest = hashlib.sha1(status.stdout.encode("utf-8", errors="surrogateescape"))
    for name, deleted in _status_paths(status.stdout):
        if not deleted:
            value = _fingerprint(path / name, content=True)
            if not value:
                return ""
            digest.update(value.encode("utf-8", errors="surrogateescape") + b"\0")
    return f"submodule:{revision}:{digest.hexdigest()}"


def _fingerprint(path: Path, *, content: bool = False) -> str:
    try:
        if path.is_symlink():
            return f"symlink:{os.readlink(path)}"
        if path.is_dir() and (path / ".git").exists():
            return _submodule(path)
        stat = path.stat()
        if stat.st_size > BIG_FILE and not content:
            return f"{stat.st_size}:{stat.st_mtime_ns}"
        digest = hashlib.sha1()
        with path.open("rb") as stream:
            while chunk := stream.read(131072):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ""


def dirty(root: Path) -> dict[str, str] | None:
    top = git(root, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return None
    listing = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if listing.returncode != 0:
        return None
    base = Path(os.path.realpath(top.stdout.strip()))
    here = os.path.realpath(root)
    found: dict[str, str] = {}
    for name, deleted in _status_paths(listing.stdout):
        rel = _relative(base, here, name)
        if rel is None:
            continue
        if deleted:
            found.setdefault(rel, DELETED)
        else:
            found[rel] = _fingerprint(root / rel)
            if not found[rel]:
                return None
    return found


def _status_paths(listing: str) -> Iterator[tuple[str, bool]]:
    parts = iter(listing.split("\0"))
    for entry in parts:
        if len(entry) < 4:
            continue
        status, name = entry[:2], entry[3:]
        deleted = "D" in status
        if deleted:
            yield name, True
        if status[0] in "RC":
            source = next(parts, None)
            if status[0] == "R" and source is not None:
                yield source, True
        if not deleted:
            yield name, False


def _relative(base: Path, here: str, name: str) -> str | None:
    rel = os.path.relpath(base / name, here).replace(os.sep, "/")
    return None if rel == ".." or rel.startswith(("../", ".engine/")) else rel


def _store(root: Path, session: str) -> Path | None:
    return statefiles.path(root, session, "snapshot")


def save(root: Path, session: str) -> None:
    target = _store(root, session)
    if target is None:
        return
    current = dirty(root)
    guarded = {name: _text(root / name) for name in (*GUARDED, *_shared_files(root))}
    statefiles.save(target, json.dumps({"head": head(root), "files": current, "guarded": guarded}))


def _shared_files(root: Path) -> list[str]:
    try:
        config = load_config(root)
    except ConfigError:
        return []
    found = [repo_relative(ref, root) for ref in config.extends]
    return [rel for rel in found if rel]


def _text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _snapshot(root: Path, session: str) -> dict:
    target = _store(root, session)
    if target is None:
        return {}
    try:
        value = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def guarded_before(root: Path, session: str) -> dict[str, str | None] | None:
    guarded = _snapshot(root, session).get("guarded")
    return guarded if isinstance(guarded, dict) else None


def touched(root: Path, session: str) -> set[str] | None:
    if not session:
        return None
    current = dirty(root)
    if current is None:
        return None
    snapshot = _snapshot(root, session)
    before = snapshot.get("files")
    if not isinstance(before, dict):
        return set(current)
    changed = {name for name, digest in current.items() if before.get(name) != digest}
    changed |= {name for name in before if name not in current}
    start = snapshot.get("head")
    end = head(root)
    if end is not None and end != start:
        if start:
            listed = git(root, "diff", "--name-only", "--no-renames", "--relative", "-z", start, end)
        else:
            listed = git(root, "ls-tree", "-r", "--name-only", "-z", end)
        if listed.returncode:
            return None
        changed |= {name for name in listed.stdout.split("\0") if name}
    return changed
