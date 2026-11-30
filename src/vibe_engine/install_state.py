from __future__ import annotations

import fcntl
import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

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


def snapshot(path: Path | None) -> Snapshot | None:
    if path is None:
        return None
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ConfigError(f"不是普通文件，请手动检查：{path}")
    return Snapshot(path.read_bytes().decode("utf-8", errors="surrogateescape"), stat.S_IMODE(mode))


def _checked_path(base: Path, key: str) -> Path:
    target = base / key
    if target.resolve() != target or target.is_symlink():
        raise ConfigError(f"路径包含符号链接，请手动检查：{target}")
    return target


def target(root: Path, key: str) -> Path | None:
    if key in LOCAL_HOOKS:
        result = git(root, "rev-parse", "--git-common-dir") if (root / ".git").exists() else None
        if result is None or result.returncode or not result.stdout.strip():
            return None
        base = (root / result.stdout.strip()).resolve()
        return _checked_path(base, "hooks/" + key.removeprefix("git:"))
    return _checked_path(root, key)


@contextmanager
def locked(root: Path) -> Iterator[None]:
    if not root.is_dir():
        raise ConfigError(f"找不到项目目录：{root}")
    handle = os.open(root, os.O_RDONLY)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConfigError("项目接入、卸载或基线记录正在进行，请稍后重试。") from exc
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
class InstallState:
    root: Path
    changes: dict[str, list[Change]] = field(default_factory=dict)
    folders: set[str] = field(default_factory=set)
    hooks_path: bool = False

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
            raise ConfigError(f"无法读取 {STATE}，请检查记录后重试。") from error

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
                if latest is None or latest == before[key]:
                    continue
                history = self.changes.setdefault(key, [])
                if history and history[-1].after == before[key]:
                    history[-1] = Change(history[-1].before, latest)
                elif key in DATA and history and history[0].before is None:
                    history[:] = [Change(None, latest)]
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
