from __future__ import annotations

import fcntl
import json
import os
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .messages import tr
from . import agents
from .config import BASELINE_NAME, CONFIG_NAME, ConfigError
from .files import git, write_atomic

STATE = ".engine/init-state.json"
IGNORE = ".engine/.gitignore"
WORKFLOW = ".github/workflows/vibe-engine.yml"
SHARED_HOOK = ".githooks/pre-commit"
LOCAL_HOOK = "git:pre-commit"
SHARED_COMMIT_MSG = ".githooks/commit-msg"
LOCAL_COMMIT_MSG = "git:commit-msg"
SHARED_PRE_PUSH = ".githooks/pre-push"
LOCAL_PRE_PUSH = "git:pre-push"
LOCAL_HOOKS = (LOCAL_HOOK, LOCAL_COMMIT_MSG, LOCAL_PRE_PUSH)
SHARED_HOOKS = (SHARED_HOOK, SHARED_COMMIT_MSG, SHARED_PRE_PUSH)
HOOKS_PATH = "core.hooksPath"
SHARED_STATE = "vibe-engine-hooks.json"
FEATURE_MAP = "docs/feature-map.md"
DATA = (CONFIG_NAME, BASELINE_NAME, FEATURE_MAP)
HOOKS = tuple(agents.HOOK_FILES.values())
SKILLS = {agents.skill_path(agent, name): name for agent in agents.AGENTS for name in agents.SKILL_NAMES}
MANAGED = (*DATA, *HOOKS, *SKILLS, WORKFLOW, SHARED_HOOK, SHARED_COMMIT_MSG, SHARED_PRE_PUSH, *LOCAL_HOOKS, IGNORE)


@dataclass(frozen=True)
class Snapshot:
    text: str
    mode: int


@dataclass(frozen=True)
class Change:
    before: Snapshot | None
    after: Snapshot


def object_from(text: str) -> dict | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _groups(data: dict) -> dict:
    value = data.get("hooks")
    return value if isinstance(value, dict) else {}


def _remove_group(groups: list, added: dict) -> None:
    owned = added["hooks"][0]
    metadata = {key: value for key, value in added.items() if key != "hooks"}
    matches = [group for group in groups if isinstance(group, dict)
               and {key: value for key, value in group.items() if key != "hooks"} == metadata
               and isinstance(group.get("hooks"), list) and owned in group["hooks"]]
    if len(matches) != 1 or matches[0]["hooks"].count(owned) != 1:
        return
    match = matches[0]
    match["hooks"].remove(owned)
    if not match["hooks"]:
        groups.remove(match)


def remove_hooks(current: Snapshot, before: dict, added: dict, *, description: bool, keep_empty: bool = False) -> Snapshot | None:
    data = object_from(current.text)
    if data is None:
        return current
    previous = _groups(before)
    hooks = _groups(data)
    for event, groups in added.items():
        active = hooks.get(event)
        if not isinstance(active, list):
            continue
        for group in groups:
            _remove_group(active, group)
        if not active and event not in previous:
            hooks.pop(event)
    if not hooks and data.get("hooks") == {} and "hooks" not in before:
        data.pop("hooks")
    if description and data.get("description") == agents.CODEX_DESCRIPTION:
        data.pop("description")
    if data == object_from(current.text):
        return current
    if not data and not keep_empty:
        return None
    rendered = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8", "backslashreplace").decode("utf-8")
    return Snapshot(rendered + "\n", current.mode)


def undo_hooks(current: Snapshot, change: Change) -> Snapshot | None:
    before = (object_from(change.before.text) if change.before else None) or {}
    after = object_from(change.after.text) or {}
    added = {}
    for event, groups in _groups(after).items():
        existing = _groups(before).get(event, [])
        if isinstance(groups, list) and isinstance(existing, list) and groups[:len(existing)] == existing:
            added[event] = groups[len(existing):]
    description = "description" not in before and after.get("description") == agents.CODEX_DESCRIPTION
    return remove_hooks(current, before, added, description=description, keep_empty=change.before is not None)


def snapshot(path: Path | None) -> Snapshot | None:
    if path is None:
        return None
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ConfigError(tr("Expected a regular file. Inspect {0} manually.").format(path))
    return Snapshot(path.read_bytes().decode("utf-8", errors="surrogateescape"), stat.S_IMODE(mode))


def _checked_path(base: Path, key: str) -> Path:
    target = base / key
    if target.resolve() != target or target.is_symlink():
        raise ConfigError(tr("Path contains a symlink. Inspect {0} manually.").format(target))
    return target


def target(root: Path, key: str) -> Path | None:
    if key in LOCAL_HOOKS:
        base = _git_dir(root, "--git-common-dir")
        return _checked_path(base, "hooks/" + key.removeprefix("git:")) if base is not None else None
    return _checked_path(root, key)


def _git_dir(root: Path, option: str) -> Path | None:
    if not (root / ".git").exists():
        return None
    result = git(root, "rev-parse", option)
    return (root / result.stdout.rstrip("\n")).resolve() if result.returncode == 0 and result.stdout else None


def worktrees(root: Path) -> list[Path]:
    result = git(root, "worktree", "list", "--porcelain", "-z")
    if result.returncode:
        raise ConfigError(tr("Cannot list Git worktrees:") + result.stderr.strip())
    return [Path(value.removeprefix("worktree ")).resolve()
            for record in result.stdout.split("\0\0")
            if (value := record.partition("\0")[0]).startswith("worktree ")]


def local_hooks_path(root: Path) -> str | None:
    result = git(root, "config", "--local", "--no-includes", "--get-all", HOOKS_PATH)
    if result.returncode == 1:
        return None
    if result.returncode:
        raise ConfigError(tr("Cannot read local Git hook settings:") + result.stderr.strip())
    return result.stdout


def uses_local_hooks_path(root: Path) -> bool:
    result = git(root, "config", "--show-scope", "--get", HOOKS_PATH)
    return result.returncode == 0 and result.stdout == "local\t.githooks\n"


@contextmanager
def git_locked(root: Path) -> Iterator[SharedHooks | None]:
    common = _git_dir(root, "--git-common-dir")
    if common is None:
        yield None
        return
    with locked(common):
        own_dir = _git_dir(root, "--absolute-git-dir")
        if own_dir is None:
            raise ConfigError(tr("Cannot locate the current Git worktree."))
        yield SharedHooks.load(common, own_dir.relative_to(common).as_posix())


@contextmanager
def locked(root: Path, *, deadline: float = 0) -> Iterator[None]:
    if not root.is_dir():
        raise ConfigError(tr("Project directory not found: {0}").format(root))
    handle = os.open(root, os.O_RDONLY)
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ConfigError(tr("Another project operation is in progress. Retry later.")) from exc
                time.sleep(min(0.05, remaining))
        yield
    finally:
        os.close(handle)


def _read_snapshot(value: object) -> Snapshot:
    if not isinstance(value, dict):
        raise TypeError
    text, mode = value.get("text"), value.get("mode")
    if not isinstance(text, str) or type(mode) is not int or not 0 <= mode <= 0o7777:
        raise ValueError
    return Snapshot(text, mode)


@dataclass
class SharedHooks:
    common: Path
    checkout: str
    owns_path: bool = False
    users: dict[str, set[str]] = field(default_factory=dict)
    changes: dict[str, Change] = field(default_factory=dict)

    @classmethod
    def load(cls, common: Path, checkout: str) -> SharedHooks:
        recorded = snapshot(_checked_path(common, SHARED_STATE))
        if recorded is None:
            return cls(common, checkout)
        try:
            data = object_from(recorded.text)
            if data is None or data.get("version") != 1 or type(data["owns_path"]) is not bool:
                raise ValueError
            users = {}
            for key, entries in data["users"].items():
                if key not in (*LOCAL_HOOKS, HOOKS_PATH) or not isinstance(entries, list):
                    raise ValueError
                for entry in entries:
                    parts = Path(entry).parts
                    if entry != "." and (len(parts) != 2 or parts[0] != "worktrees" or parts[1] == ".."):
                        raise ValueError
                users[key] = {entry for entry in entries if (common / entry).is_dir()}
            changes = {}
            for key, row in data["changes"].items():
                if key not in LOCAL_HOOKS:
                    raise ValueError
                changes[key] = Change(_read_snapshot(row["before"]) if row["before"] is not None else None,
                                      _read_snapshot(row["after"]))
            return cls(common, checkout, data["owns_path"], users, changes)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise ConfigError(tr("Cannot read Git hook installation record {0}.").format(common / SHARED_STATE)) from error

    def save(self) -> None:
        path = _checked_path(self.common, SHARED_STATE)
        if not self.owns_path and not self.changes:
            path.unlink(missing_ok=True)
            return
        data = {"version": 1, "owns_path": self.owns_path,
                "users": {key: sorted(entries) for key, entries in self.users.items() if entries},
                "changes": {key: asdict(change) for key, change in self.changes.items()}}
        write_atomic(path, json.dumps(data, indent=2) + "\n", mode=0o600)

    def other_users(self, key: str) -> bool:
        return bool(self.users.get(key, set()) - {self.checkout})

    def claim(self, key: str) -> None:
        self.users.setdefault(key, set()).add(self.checkout)
        self.save()

    def release(self, key: str) -> None:
        self.users.get(key, set()).discard(self.checkout)

    def finish_local(self, keys: set[str]) -> None:
        for key in keys.intersection(LOCAL_HOOKS):
            self.release(key)
            if not self.other_users(key):
                self.changes.pop(key, None)
        self.save()

    def track_local(self, key: str, before: Snapshot | None, after: Snapshot | None) -> None:
        if after is None:
            return
        saved = self.changes.get(key)
        if before != after:
            self.changes[key] = Change(saved.before if saved and saved.after == before else before, after)
        if self.changes.get(key) and self.changes[key].after == after:
            self.claim(key)


@dataclass
class InstallState:
    root: Path
    changes: dict[str, list[Change]] = field(default_factory=dict)
    folders: set[str] = field(default_factory=set)
    hooks_path: bool = False
    shared: SharedHooks | None = None

    @classmethod
    def load(cls, root: Path) -> InstallState | None:
        recorded = snapshot(_checked_path(root, STATE))
        if recorded is None:
            return None
        try:
            data = object_from(recorded.text)
            if data is None or data.get("version") != 1 or type(data["hooks_path"]) is not bool:
                raise ValueError
            changes = {}
            for key, history in data["changes"].items():
                if key not in MANAGED or not isinstance(history, list) or not history:
                    raise ValueError
                changes[key] = [Change(_read_snapshot(row["before"]) if row["before"] is not None else None,
                                       _read_snapshot(row["after"])) for row in history]
            folders = set(data["folders"])
            allowed = {part.as_posix() for key in (*MANAGED, STATE) for part in Path(key).parents if part != Path(".")}
            if not folders <= allowed:
                raise ValueError
            return cls(root, changes, folders, data["hooks_path"])
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise ConfigError(tr("Cannot read {0}. Check the record and retry.").format(STATE)) from error

    def save(self) -> None:
        data = {"version": 1, "hooks_path": self.hooks_path, "folders": sorted(self.folders),
                "changes": {key: [asdict(change) for change in history] for key, history in self.changes.items()}}
        write_atomic(_checked_path(self.root, STATE), json.dumps(data, indent=2) + "\n", mode=0o600)

    @contextmanager
    def track(self, *keys: str) -> Iterator[None]:
        paths = {key: target(self.root, key) for key in keys}
        before = {key: snapshot(path) for key, path in paths.items()}
        missing = {part.as_posix() for key in keys if key not in LOCAL_HOOKS for part in Path(key).parents
                   if not (self.root / part).exists()}
        try:
            yield
        finally:
            dirty = False
            for key, path in paths.items():
                latest = snapshot(path)
                if self.shared is not None and key in LOCAL_HOOKS:
                    self.shared.track_local(key, before[key], latest)
                    continue
                if latest is None or latest == before[key]:
                    continue
                history = self.changes.setdefault(key, [])
                if history and history[-1].after == before[key]:
                    history[-1] = Change(history[-1].before, latest)
                elif key in (*HOOKS, IGNORE) or not history:
                    history.append(Change(before[key], latest))
                else:
                    history[:] = [Change(before[key], latest)]
                dirty = True
            if dirty:
                self.folders.update(name for name in missing if (self.root / name).is_dir())
                self.save()


def replace(path: Path, value: Snapshot | None) -> None:
    if value is None:
        path.unlink(missing_ok=True)
    else:
        write_atomic(path, value.text.encode("utf-8", errors="surrogateescape"), mode=value.mode)
