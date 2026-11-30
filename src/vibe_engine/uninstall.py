from __future__ import annotations

import json
import os
import shlex
from contextlib import suppress
from pathlib import Path

from . import agents, engine_dir, scaffold
from . import install_state as state
from .config import CONFIG_NAME, ConfigError, load_config
from .files import git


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


def _remove_hooks(current: state.Snapshot, before: dict, added: dict, *, description: bool, keep_empty: bool = False) -> state.Snapshot | None:
    data = state.object_from(current.text)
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
    if data == state.object_from(current.text):
        return current
    if not data and not keep_empty:
        return None
    rendered = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8", "backslashreplace").decode("utf-8")
    return state.Snapshot(rendered + "\n", current.mode)


def _undo_hooks(current: state.Snapshot, change: state.Change) -> state.Snapshot | None:
    before = (state.object_from(change.before.text) if change.before else None) or {}
    after = state.object_from(change.after.text) or {}
    added = {}
    for event, groups in _groups(after).items():
        existing = _groups(before).get(event, [])
        if isinstance(groups, list) and isinstance(existing, list) and groups[:len(existing)] == existing:
            added[event] = groups[len(existing):]
    description = "description" not in before and after.get("description") == agents.CODEX_DESCRIPTION
    return _remove_hooks(current, before, added, description=description, keep_empty=change.before is not None)


def _undo_ignore(current: state.Snapshot, change: state.Change) -> state.Snapshot | None:
    before = change.before.text.splitlines() if change.before else []
    added = set(change.after.text.splitlines()) - set(before)
    lines = current.text.splitlines(keepends=True)
    kept = [line for line in lines if line.rstrip("\r\n") not in added]
    return state.Snapshot("".join(kept), current.mode) if kept or change.before else None


def _undo(key: str, current: state.Snapshot | None, history: list[state.Change]) -> tuple[state.Snapshot | None, bool]:
    if key in state.DATA and history[0].before is None:
        return None, True
    for change in reversed(history):
        if current is None or current == change.before:
            continue
        if current == change.after:
            current = change.before
        elif key in state.HOOKS:
            current = _undo_hooks(current, change)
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
    return any(_matches_workflow(text, scaffold.workflow_template(root, enabled, base))
               for base in bases for enabled in (False, True))


def _legacy(root: Path, key: str, current: state.Snapshot) -> state.Snapshot | None:
    if key == CONFIG_NAME and any(current.text == scaffold.render_config(profile) for profile in scaffold.PROFILES):
        return None
    if key == state.FEATURE_MAP and current.text == scaffold._template("feature-map.md"):
        return None
    if key in state.HOOKS:
        agent = next(name for name, path in agents.HOOK_FILES.items() if path == key)
        return _remove_hooks(current, {}, agents.project_groups(agent), description=False)
    if key in (state.SHARED_HOOK, state.LOCAL_HOOK) and current.text == scaffold.GIT_HOOK:
        return None
    if key in (state.SHARED_PRE_PUSH, state.LOCAL_PRE_PUSH) and current.text == scaffold.PRE_PUSH_HOOK:
        return None
    if key == state.WORKFLOW and _generated_workflow(root, current.text):
        return None
    if key in state.SKILLS and current.text == scaffold._template(scaffold.template_skill(state.SKILLS[key])):
        return None
    return current


def _restore_hooks_path(root: Path, updates: dict[str, tuple[Path, state.Snapshot | None]]) -> tuple[bool, str]:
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


def _uninstall(root: Path, *, apply: bool, purge: bool) -> list[str]:
    recorded = state.InstallState.load(root)
    lines = ["项目卸载：" if apply else "项目卸载预览（未修改文件）："]
    if recorded is None:
        lines.append("没有安装记录，按生成内容识别旧版接入，Git 钩子路径需手动核对。")
    keys = recorded.changes if recorded else dict.fromkeys(state.MANAGED)
    updates: dict[str, tuple[Path, state.Snapshot | None]] = {}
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
    restore = False
    if recorded and recorded.hooks_path:
        restore, message = _restore_hooks_path(root, updates)
        if message:
            lines.append(message)
        if restore or not message:
            recorded.hooks_path = False
    receipt = bool(recorded and (recorded.hooks_path or any(
        key != state.IGNORE and key not in done for key in recorded.changes
    ) or any(
        updates[key][1] is not None if key in updates else _exists(root, key)
        for key in state.MANAGED if key != state.IGNORE
    )))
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
    return lines
