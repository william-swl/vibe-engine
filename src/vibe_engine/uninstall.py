from __future__ import annotations

import os
import shlex
from contextlib import suppress
from pathlib import Path
from typing import Optional

from .messages import tr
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


def _templates(name: str) -> tuple[str, ...]:
    return tuple(scaffold._template(item) for item in scaffold.localized_names(name))


def _legacy(root: Path, key: str, current: state.Snapshot) -> state.Snapshot | None:
    if key == CONFIG_NAME and any(current.text == scaffold.render_config(profile, language)
                                   for profile in scaffold.PROFILES for language in scaffold.CONFIG_TEMPLATES):
        return None
    if key == state.FEATURE_MAP and current.text in _templates("feature-map.md"):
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
    if key in state.SKILLS and current.text in _templates(scaffold.template_skill(state.SKILLS[key])):
        return None
    return current


def _committed(root: Path, paths: tuple[str, ...]) -> set[str]:
    if not (root / ".git").exists() or git(root, "rev-parse", "--verify", "-q", "HEAD").returncode:
        return set()
    result = git(root, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *paths)
    if result.returncode:
        raise ConfigError(tr("Cannot determine whether Git hooks are tracked: ") + result.stderr.strip())
    return set(result.stdout.split("\0")) & set(paths)


def _tracked_hooks(root: Path) -> set[str]:
    return _committed(root, state.SHARED_HOOKS)


def _staged_only(root: Path, updates: _FileUpdates) -> list[str]:
    deleted = tuple(key for key, (_, desired) in updates.items() if desired is None and key not in state.LOCAL_HOOKS)
    if not deleted or not (root / ".git").exists():
        return []
    listed = git(root, "ls-files", "-z", "--", *deleted)
    if listed.returncode:
        return []
    staged = set(listed.stdout.split("\0")) & set(deleted)
    committed = _committed(root, deleted)
    return [key for key in deleted if key in staged and key not in committed
            and git(root, "diff", "--quiet", "--no-ext-diff", "--no-textconv", "--", key).returncode == 0]


def _pristine_hooks(root: Path, tracked: set[str]) -> set[str]:
    pristine = set()
    for key in tracked:
        try:
            current = state.snapshot(state.target(root, key))
        except ConfigError:
            continue
        if current and current.mode & 0o111 and _legacy(root, key, current) is None and all(
            git(root, "diff", "--quiet", "--no-ext-diff", "--no-textconv", *args, "--", key).returncode == 0
            for args in ((), ("--cached", "HEAD"))
        ):
            pristine.add(key)
    return pristine


def _remaining_hooks(root: Path, updates: _FileUpdates, pristine: set[str]) -> bool:
    folder = root / ".githooks"
    if folder.is_symlink():
        return True
    for path in folder.iterdir() if folder.is_dir() else ():
        key = path.relative_to(root).as_posix()
        if path.name.endswith(".sample") or key in pristine:
            continue
        if key in updates:
            desired = updates[key][1]
            if desired is not None and desired.mode & 0o111:
                return True
        elif path.is_file() and os.access(path, os.X_OK):
            return True
    return False


def _other_worktree_hooks(root: Path, *, inferred: bool) -> bool:
    for checkout in state.worktrees(root):
        if checkout == root or not (checkout / ".git").exists():
            continue
        configured = git(checkout, "config", "--get", state.HOOKS_PATH)
        if configured.returncode == 0 and configured.stdout != ".githooks\n":
            continue
        pristine = set() if inferred else _pristine_hooks(checkout, _tracked_hooks(checkout))
        if _remaining_hooks(checkout, {}, pristine):
            return True
    return False


def uninstall(root: Path, *, apply: bool = False, purge: bool = False) -> list[str]:
    root = root.resolve()
    try:
        with state.locked(root), state.git_locked(root) as shared:
            return _uninstall(root, shared, apply=apply, purge=purge)
    except OSError as error:
        raise ConfigError(tr("Uninstall failed: {0}").format(error)) from error


def _exists(root: Path, key: str) -> bool:
    try:
        path = state.target(root, key)
        return path is not None and os.path.lexists(path)
    except ConfigError:
        return True


def _keep_hook(key: str, tracked: set[str], shared: state.SharedHooks | None) -> str:
    if key in tracked:
        return tr("Tracked by Git.")
    if shared and shared.other_users(key):
        return tr("Used by other worktrees.")
    return ""


def _file_updates(
    root: Path, histories: dict[str, list[state.Change]] | None, shared: state.SharedHooks | None,
    tracked: set[str], lines: list[str], *, purge: bool,
) -> tuple[_FileUpdates, set[str]]:
    common_changes = shared.changes if shared else {}
    keys = dict.fromkeys((*histories, *common_changes)) if histories is not None else state.MANAGED
    updates: _FileUpdates = {}
    done = set()
    for key in keys:
        if key == state.IGNORE or (key in state.DATA and not purge):
            continue
        keep = _keep_hook(key, tracked, shared)
        if keep:
            lines.append(tr("Keep {0}: {1}").format(key, keep))
            done.add(key)
            continue
        try:
            path = state.target(root, key)
            current = state.snapshot(path)
        except ConfigError as error:
            lines.append(tr("Keep {0}: {1}").format(key, error))
            continue
        if path is None or current is None:
            done.add(key)
            continue
        history = [common_changes[key]] if key in common_changes else histories.get(key) if histories is not None else None
        if history is None:
            desired = _legacy(root, key, current)
        else:
            desired, complete = _undo(key, current, history)
            if not complete:
                lines.append(tr("Keep {0}: modified since installation. Review manually.").format(key))
                continue
        done.add(key)
        if desired != current:
            updates[key] = (path, desired)
        elif history is None and key not in state.HOOKS:
            lines.append(tr("Keep {0}: cannot confirm it was generated.").format(key))
    return updates, done


def _can_restore_hooks_path(
    root: Path, shared: state.SharedHooks, updates: _FileUpdates, pristine: set[str], *, inferred: bool,
) -> tuple[bool, str]:
    current = state.local_hooks_path(root)
    if current is None:
        return False, ""
    if current != ".githooks\n":
        return False, tr("Keep core.hooksPath: changed or unreadable.")
    if not state.uses_local_hooks_path(root):
        return False, tr("Keep core.hooksPath: active Git hook settings changed.")
    if shared.other_users(state.HOOKS_PATH) or _other_worktree_hooks(root, inferred=inferred):
        return False, tr("Keep core.hooksPath: used by other worktrees.")
    if _remaining_hooks(root, updates, pristine):
        return False, tr("Keep core.hooksPath: other executable hooks in .githooks.")
    return True, tr("Remove local core.hooksPath = .githooks")


def _plan_hooks_path(
    root: Path, recorded: state.InstallState | None, shared: state.SharedHooks | None,
    updates: _FileUpdates, pristine: set[str], lines: list[str],
) -> bool:
    if shared is None:
        if recorded and recorded.hooks_path:
            lines.append(tr("Keep core.hooksPath: original repository not found."))
        return False
    owned = bool(recorded and (recorded.hooks_path or shared.owns_path))
    if not owned and not pristine:
        return False
    restore, message = _can_restore_hooks_path(root, shared, updates, pristine, inferred=not owned)
    if message:
        lines.append(message)
    if recorded:
        recorded.hooks_path = owned and not restore and bool(message) and not shared.other_users(state.HOOKS_PATH)
    if restore or not message:
        shared.owns_path = False
    elif owned:
        shared.owns_path = True
    shared.release(state.HOOKS_PATH)
    return restore


def _would_purge_user_data(root: Path, updates: _FileUpdates) -> bool:
    for key in state.DATA:
        try:
            current = updates[key][1] if key in updates else state.snapshot(state.target(root, key))
        except ConfigError:
            continue
        if current is not None and _legacy(root, key, current) is None:
            return True
    return False


def _needs_receipt(recorded: state.InstallState | None, updates: _FileUpdates, done: set[str]) -> bool:
    return bool(recorded and (recorded.hooks_path or any(
        key != state.IGNORE and key not in done for key in recorded.changes
    ) or _would_purge_user_data(recorded.root, updates)))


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
            lines.append(tr("Keep {0}: {1}").format(state.IGNORE, error))
        else:
            if desired != current:
                updates[state.IGNORE] = (path, desired)


def _unstage(root: Path, keys: list[str]) -> None:
    if not keys:
        return
    result = git(root, "rm", "--cached", "--quiet", "--", *keys)
    if result.returncode:
        raise ConfigError(tr("Cannot remove generated files from the Git index: ") + result.stderr.strip())


def _apply_uninstall(
    root: Path, recorded: state.InstallState | None, shared: state.SharedHooks | None,
    updates: _FileUpdates, done: set[str], *, restore: bool, receipt: bool, unstage: list[str],
) -> None:
    if restore:
        result = git(root, "config", "--local", "--unset", state.HOOKS_PATH, "^\\.githooks$")
        if result.returncode:
            raise ConfigError(tr("Cannot restore core.hooksPath: ") + result.stderr.strip())
    for path, desired in updates.values():
        state.replace(path, desired)
    _unstage(root, unstage)
    if shared:
        shared.finish_local(done)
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


def _uninstall(root: Path, shared: state.SharedHooks | None, *, apply: bool, purge: bool) -> list[str]:
    recorded = state.InstallState.load(root)
    lines = [tr("Project uninstall:") if apply else tr("Uninstall preview (no files modified):")]
    if recorded is None:
        lines.append(tr("No installation record. Only recognized generated files and confirmed hook settings can be removed."))
    tracked = _tracked_hooks(root)
    histories = recorded.changes if recorded else None
    updates, done = _file_updates(root, histories, shared, tracked, lines, purge=purge)
    restore = _plan_hooks_path(root, recorded, shared, updates, _pristine_hooks(root, tracked), lines)
    receipt = _needs_receipt(recorded, updates, done)
    _plan_ignore(root, recorded, updates, lines, receipt=receipt)
    unstage = _staged_only(root, updates)
    for key, (path, desired) in updates.items():
        label = str(path) if key in state.LOCAL_HOOKS else key
        action = tr("Delete and unstage") if key in unstage else tr("Delete") if desired is None else tr("Restore or clean")
        lines.append(f"{action} {label}")
    if not updates and not restore:
        lines.append(tr("Nothing to remove automatically."))
    if not purge:
        lines.append(tr("Keep configuration, baseline and feature map. Use --purge to preview their removal."))
    elif recorded:
        lines.extend(tr("Keep {0}: no record of installation.").format(key) for key in state.DATA
                     if key not in recorded.changes and _exists(root, key))
    if not apply:
        lines.append(tr("Use --yes to apply."))
        return lines
    _apply_uninstall(root, recorded, shared, updates, done, restore=restore, receipt=receipt, unstage=unstage)
    return lines
