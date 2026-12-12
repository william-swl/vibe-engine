from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .messages import tr
from . import install_state
from .config import Config, ConfigError, DevelopmentPlans
from .files import git, in_work_tree, write_atomic
from .model import Violation

MARKER = "<!-- vibe-engine: development-plan -->"
MANAGED_IGNORE = "# vibe-engine development_plans\n"


def instructions(plans: DevelopmentPlans) -> str:
    tracking = "may be tracked in Git" if plans.git_tracked else "must not be tracked in Git"
    return (
        f"Development plans: classify by content (designs, task breakdowns, delivery steps). "
        f"Write them to {plans.directory}/ ({tracking}) with {MARKER} on line 1. "
        "Keep the marker when editing existing plans. Only applies when saving a plan to a file."
    )


def _marked(text: object) -> bool:
    return isinstance(text, str) and text.removeprefix("\ufeff").lstrip().partition("\n")[0].rstrip() == MARKER


def is_plan(path: Path, fields: dict, root: Path) -> bool:
    if _marked(fields.get("content")) or _marked(fields.get("new_string")):
        return True
    edits = fields.get("edits")
    if isinstance(edits, list) and any(isinstance(edit, dict) and _marked(edit.get("new_string")) for edit in edits):
        return True
    if root in path.resolve().parents and path.is_file():
        with path.open("rb") as existing:
            return _marked(existing.read(4096).decode("utf-8", errors="replace"))
    return False


def _directory(root: Path, plans: DevelopmentPlans) -> Path:
    directory = root / plans.directory
    if directory.resolve() != directory or (directory.exists() and not directory.is_dir()):
        raise ConfigError(tr("Plan directory must be a regular directory in the repository: {0}/").format(plans.directory))
    return directory


def _ignored(root: Path, relative: str) -> bool:
    result = git(root, "check-ignore", "--no-index", "-q", "--", relative)
    if result.returncode not in (0, 1):
        raise ConfigError(tr("Cannot check Git ignore status for development plans: {0}").format(result.stderr.strip()))
    return result.returncode == 0


def _tracked(root: Path, relative: str) -> bool:
    result = git(root, "ls-files", "-z", "--", f":(literal){relative}")
    if result.returncode:
        raise ConfigError(tr("Cannot check tracked development plans: {0}").format(result.stderr.strip()))
    return bool(result.stdout)


def _ignore_update(root: Path, plans: DevelopmentPlans) -> tuple[Path, str, str]:
    _directory(root, plans)
    has_git = in_work_tree(root)
    if has_git and not plans.git_tracked and _tracked(root, f"{plans.directory}/"):
        raise ConfigError(tr("{0}/ already contains tracked files. Move them or set git_tracked = true.").format(plans.directory))
    path = root / ".gitignore"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ConfigError(tr("The root .gitignore must be a regular file."))
    original = path.read_bytes().decode("utf-8", errors="surrogateescape") if path.exists() else ""
    updated = original
    rule = f"/{plans.directory}/"
    managed_rule = MANAGED_IGNORE + rule + "\n"
    if plans.git_tracked:
        updated = re.sub(r"(?m)^" + re.escape(managed_rule), "", original)
    elif rule not in original.splitlines():
        if updated and not updated.endswith("\n"):
            updated += "\n"
        updated += managed_rule
    return path, original, updated


def preview_ignore(config: Config) -> str:
    plans = config.development_plans
    if plans is None:
        return tr("keep the existing ignore rule for")
    _, original, updated = _ignore_update(config.root, plans)
    if original == updated:
        return tr("keep existing content for")
    action = tr("remove the engine rule for") if plans.git_tracked else tr("add an ignore rule for")
    return tr(".gitignore will {0} /{1}/").format(action, plans.directory)


@contextmanager
def updating_ignore(config: Config) -> Iterator[None]:
    plans = config.development_plans
    if plans is None:
        yield
        return
    root = config.root.resolve()
    path, original, updated = _ignore_update(root, plans)
    existed = path.exists()
    encoded = updated.encode("utf-8", errors="surrogateescape")
    if updated != original:
        write_atomic(path, encoded)
    try:
        if in_work_tree(root) and _ignored(root, f"{plans.directory}/vibe-engine-plan-ignore-probe.md") == plans.git_tracked:
            raise ConfigError(tr("Ignore rules for {0}/ conflict with git_tracked. Check existing rules.").format(plans.directory))
        yield
    except (ConfigError, OSError, KeyboardInterrupt):
        if updated != original and not path.is_symlink() and path.is_file() and path.read_bytes() == encoded:
            if existed:
                write_atomic(path, original.encode("utf-8", errors="surrogateescape"))
            else:
                path.unlink(missing_ok=True)
        raise


def sync_ignore(config: Config) -> None:
    with updating_ignore(config):
        pass


def validate_path(config: Config, path: Path, plans: DevelopmentPlans) -> None:
    root = config.root.resolve()
    directory = _directory(root, plans)
    parents = path.absolute().parents
    under_configured_path = any(
        parent / plans.directory in parents and parent.resolve() == root for parent in parents
    )
    if directory not in path.resolve().parents or not under_configured_path:
        raise ConfigError(tr("Save development plans under {0}/ in the repository: {1}").format(plans.directory, path))


def validate_tracking(config: Config, path: Path, plans: DevelopmentPlans) -> None:
    root = config.root.resolve()
    if not in_work_tree(root):
        return
    relative = path.resolve().relative_to(root).as_posix()
    if not plans.git_tracked and _tracked(root, relative):
        raise ConfigError(tr("Development plan is already tracked: {0}. Remove it from the index.").format(relative))
    if _ignored(root, relative) == plans.git_tracked:
        raise ConfigError(tr("Ignore rules for the plan conflict with git_tracked: {0}. Run `vibe-engine init` to check.").format(relative))


def prepare(config: Config, path: Path, fields: dict) -> None:
    plans = config.development_plans
    if plans is None or not is_plan(path, fields, config.root):
        return
    validate_path(config, path, plans)
    with install_state.locked(config.root):
        sync_ignore(config)
        validate_tracking(config, path, plans)


def violations(config: Config, paths: set[str]) -> list[Violation]:
    plans = config.development_plans
    if plans is None:
        return []
    found = []
    for relative in sorted(paths):
        path = config.root / relative
        try:
            if is_plan(path, {}, config.root):
                validate_path(config, path, plans)
                validate_tracking(config, path, plans)
        except (ConfigError, OSError) as error:
            found.append(Violation("engine:development-plan", relative, 1, str(error), MARKER))
    return found
