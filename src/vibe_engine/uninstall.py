from __future__ import annotations

import os
import shlex
from contextlib import suppress
from pathlib import Path
from typing import Optional

from . import agents, engine_dir, scaffold
from . import install_state as state
from .config import CONFIG_NAME, ConfigError, load_config
from .files import git

_FileUpdates = dict[str, tuple[Path, Optional[state.Snapshot]]]


def _undo_ignore(current: state.Snapshot, change: state.Change) -> state.Snapshot | None:
    before = change.before.text.splitlines() if change.before else []
    added = set(change.after.text.splitlines()) - set(before)
    lines = current.text.splitlines(keepends=True)
    kept = [line for line in lines if line.rstrip("\r\n") not in added]
    return state.Snapshot("".join(kept), current.mode) if kept or change.before else None


def _undo(key: str, current: state.Snapshot | None, history: list[state.Change]) -> tuple[state.Snapshot | None, bool]:
    for change in reversed(history):
        if current is None or current == change.before:
            continue
        if current == change.after:
            current = change.before
        elif key in state.HOOKS:
            current = state.undo_hooks(current, change)
        elif key == state.IGNORE:
            current = _undo_ignore(current, change)
        else:
            return current, False
    return current, True


def _matches_workflow(text: str, template: str) -> bool:
    prefix, _, suffix = template.partition(scaffold.SPEC_MARKER)
    if not text.startswith(prefix) or not text.endswith(suffix):
        return False
    quoted = text[len(prefix):-len(suffix)]
    try:
        words = shlex.split(quoted)
    except ValueError:
        return False
    return len(words) == 1 and "\n" not in quoted and quoted == shlex.quote(words[0])


def _generated_workflow(root: Path, text: str) -> bool:
    bases = {"main"}
    with suppress(ConfigError, OSError):
        bases.add(load_config(root).git_workflow.base)
    dependency_setups = ((), ("npm",), ("uv",), ("pnpm",), ("uv", "pnpm"))
    return any(_matches_workflow(text, scaffold.workflow_template(root, enabled, base, deps=deps))
               for base in bases for enabled in (False, True) for deps in dependency_setups)


def _legacy(root: Path, key: str, current: state.Snapshot) -> state.Snapshot | None:
    if key == CONFIG_NAME and any(current.text == scaffold.render_config(profile) for profile in scaffold.PROFILES):
        return None
    if key == state.FEATURE_MAP and current.text == scaffold._template("feature-map.md"):
        return None
    if key in state.HOOKS:
        agent = next(name for name, path in agents.HOOK_FILES.items() if path == key)
        return state.remove_hooks(current, {}, agents.project_groups(agent), description=agent == agents.CODEX)
    if key in (state.SHARED_HOOK, state.LOCAL_HOOK) and current.text == scaffold.GIT_HOOK:
        return None
    if key in (state.SHARED_COMMIT_MSG, state.LOCAL_COMMIT_MSG) and current.text == scaffold._template("commit-msg"):
        return None
    if key in (state.SHARED_PRE_PUSH, state.LOCAL_PRE_PUSH) and current.text == scaffold.PRE_PUSH_HOOK:
        return None
    if key == state.WORKFLOW and _generated_workflow(root, current.text):
        return None
    if key in state.SKILLS and current.text == scaffold._template(scaffold.template_skill(state.SKILLS[key])):
        return None
    return current


def _restore_hooks_path(root: Path, updates: _FileUpdates) -> tuple[bool, str]:
    if not (root / ".git").exists():
        return False, "保留 core.hooksPath：找不到接入时的 Git 仓库。"
    current = git(root, "config", "--local", "--get-all", "core.hooksPath")
    if current.returncode == 1:
        return False, ""
    if current.returncode != 0 or current.stdout != ".githooks\n":
        return False, "保留 core.hooksPath：它已变更或无法读取。"
    folder = root / ".githooks"
    if folder.is_symlink():
        return False, "保留 core.hooksPath：无法确认 .githooks 中的钩子可以停用。"
    try:
        shared = updates[state.SHARED_HOOK][1] if state.SHARED_HOOK in updates else state.snapshot(state.target(root, state.SHARED_HOOK))
    except ConfigError:
        return False, "保留 core.hooksPath：无法确认 .githooks 中的钩子可以停用。"
    custom = shared is not None and shared.text != scaffold.GIT_HOOK and bool(shared.mode & 0o111)
    remaining = (path for path in folder.iterdir() if path.name != "pre-commit" and not path.name.endswith(".sample")) if folder.is_dir() else ()
    removed = {path for path, desired in updates.values() if desired is None or not desired.mode & 0o111}
    restored = {path for key, (path, desired) in updates.items()
                if key in (state.SHARED_COMMIT_MSG, state.SHARED_PRE_PUSH) and desired is not None and desired.mode & 0o111}
    if custom or restored or any(path not in removed and path.is_file() and os.access(path, os.X_OK) for path in remaining):
        return False, "保留 core.hooksPath：.githooks 中还有其他可执行钩子。"
    return True, "撤销本地 Git 配置 core.hooksPath = .githooks"


def uninstall(root: Path, *, apply: bool = False, purge: bool = False) -> list[str]:
    root = root.resolve()
    try:
        with state.locked(root):
            return _uninstall(root, apply=apply, purge=purge)
    except OSError as error:
        raise ConfigError(f"卸载操作无法完成：{error}") from error


def _exists(root: Path, key: str) -> bool:
    try:
        path = state.target(root, key)
        return path is not None and os.path.lexists(path)
    except ConfigError:
        return True


def _file_updates(
    root: Path, recorded: state.InstallState | None, lines: list[str], *, purge: bool,
) -> tuple[_FileUpdates, set[str]]:
    keys = recorded.changes if recorded else dict.fromkeys(state.MANAGED)
    updates: _FileUpdates = {}
    done = set()
    for key in keys:
        if key == state.IGNORE or (key in state.DATA and not purge):
            continue
        try:
            path = state.target(root, key)
            current = state.snapshot(path)
        except ConfigError as error:
            lines.append(f"保留 {key}：{error}")
            continue
        if path is None or current is None:
            done.add(key)
            continue
        if recorded is None:
            desired = _legacy(root, key, current)
        else:
            desired, complete = _undo(key, current, recorded.changes[key])
            if not complete:
                lines.append(f"保留 {key}：接入之后有修改，请手动核对。")
                continue
        done.add(key)
        if desired != current:
            updates[key] = (path, desired)
        elif recorded is None and key not in state.HOOKS:
            lines.append(f"保留 {key}：无法确认是生成文件。")
    return updates, done


def _plan_hooks_path(root: Path, recorded: state.InstallState | None, updates: _FileUpdates, lines: list[str]) -> bool:
    restore = False
    if recorded and recorded.hooks_path:
        restore, message = _restore_hooks_path(root, updates)
        if message:
            lines.append(message)
        if restore or not message:
            recorded.hooks_path = False
    return restore


def _needs_receipt(root: Path, recorded: state.InstallState | None, updates: _FileUpdates, done: set[str]) -> bool:
    return bool(recorded and (recorded.hooks_path or any(
        key != state.IGNORE and key not in done for key in recorded.changes
    ) or any(
        updates[key][1] is not None if key in updates else _exists(root, key)
        for key in state.MANAGED if key != state.IGNORE
    )))


def _plan_ignore(
    root: Path, recorded: state.InstallState | None, updates: _FileUpdates, lines: list[str], *, receipt: bool,
) -> None:
    if recorded and state.IGNORE in recorded.changes and not receipt and not any(
        (root / ".engine" / name).exists() for name in engine_dir.LOCAL_FILES
    ):
        path = root / state.IGNORE
        try:
            current = state.snapshot(state.target(root, state.IGNORE))
            desired, _ = _undo(state.IGNORE, current, recorded.changes[state.IGNORE])
        except ConfigError as error:
            lines.append(f"保留 {state.IGNORE}：{error}")
        else:
            if desired != current:
                updates[state.IGNORE] = (path, desired)


def _apply_uninstall(
    root: Path, recorded: state.InstallState | None, updates: _FileUpdates, done: set[str], *, restore: bool, receipt: bool,
) -> None:
    if restore:
        result = git(root, "config", "--local", "--unset", "core.hooksPath", "^\\.githooks$")
        if result.returncode:
            raise ConfigError("无法恢复 core.hooksPath：" + result.stderr.strip())
    for path, desired in updates.values():
        state.replace(path, desired)
    if recorded:
        if receipt:
            for key in done:
                recorded.changes.pop(key, None)
            recorded.save()
        else:
            (root / state.STATE).unlink()
        for name in sorted(recorded.folders, key=lambda name: len(Path(name).parts), reverse=True):
            with suppress(OSError, ConfigError):
                folder = state.target(root, name)
                if folder is not None:
                    folder.rmdir()


def _uninstall(root: Path, *, apply: bool, purge: bool) -> list[str]:
    recorded = state.InstallState.load(root)
    lines = ["项目卸载：" if apply else "项目卸载预览（未修改文件）："]
    if recorded is None:
        lines.append("没有安装记录，按生成内容识别旧版接入，Git 钩子路径需手动核对。")
    updates, done = _file_updates(root, recorded, lines, purge=purge)
    restore = _plan_hooks_path(root, recorded, updates, lines)
    receipt = _needs_receipt(root, recorded, updates, done)
    _plan_ignore(root, recorded, updates, lines, receipt=receipt)
    for key, (path, desired) in updates.items():
        label = str(path) if key in state.LOCAL_HOOKS else key
        lines.append(f"{'删除' if desired is None else '还原或清理'} {label}")
    if not updates and not restore:
        lines.append("没有可自动移除的接入内容。")
    if not purge:
        lines.append("保留规则配置、基线和功能地图。使用 --purge 可预览清理数据。")
    elif recorded:
        lines.extend(f"保留 {key}：没有本次接入写入的记录。" for key in state.DATA
                     if key not in recorded.changes and _exists(root, key))
    if not apply:
        lines.append("添加 --yes 执行。")
        return lines
    _apply_uninstall(root, recorded, updates, done, restore=restore, receipt=receipt)
    return lines
