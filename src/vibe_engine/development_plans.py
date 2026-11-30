from __future__ import annotations

import re
from pathlib import Path

from . import install_state
from .config import Config, ConfigError, DevelopmentPlans
from .files import git, in_work_tree, write_atomic
from .model import Violation

MARKER = "<!-- vibe-engine: development-plan -->"
MANAGED_IGNORE = "# vibe-engine development_plans\n"


def instructions(plans: DevelopmentPlans) -> str:
    tracking = "可以纳入 Git" if plans.git_tracked else "不得加入 Git"
    return (
        f"开发计划：根据内容判断文件是否为开发计划（例如待实施的设计、任务拆分和交付步骤）。"
        f"若是，把文件写到仓库的 {plans.directory}/，{tracking}；在文件第一行写入 {MARKER}。"
        "编辑已有开发计划时保留标记。只有在需要把计划保存为文件时才适用。"
    )


def _marked(text: object) -> bool:
    return isinstance(text, str) and text.removeprefix("﻿").lstrip().partition("\n")[0].rstrip() == MARKER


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
        raise ConfigError(f"开发计划目录必须是仓库内的普通目录：{plans.directory}/")
    return directory


def _ignored(root: Path, relative: str) -> bool:
    result = git(root, "check-ignore", "--no-index", "-q", "--", relative)
    if result.returncode not in (0, 1):
        raise ConfigError(f"无法检查开发计划的 Git 忽略状态：{result.stderr.strip()}")
    return result.returncode == 0


def _tracked(root: Path, relative: str) -> bool:
    result = git(root, "ls-files", "-z", "--", f":(literal){relative}")
    if result.returncode:
        raise ConfigError(f"无法检查已跟踪的开发计划：{result.stderr.strip()}")
    return bool(result.stdout)


def sync_ignore(config: Config) -> None:
    plans = config.development_plans
    if plans is None:
        return
    root = config.root.resolve()
    _directory(root, plans)
    has_git = in_work_tree(root)
    if has_git and not plans.git_tracked and _tracked(root, f"{plans.directory}/"):
        raise ConfigError(f"{plans.directory}/ 已含 Git 跟踪的文件。请迁移这些文件或设置 git_tracked = true。")
    path = root / ".gitignore"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ConfigError("仓库根目录的 .gitignore 必须是普通文件。")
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
    if updated != original:
        write_atomic(path, updated.encode("utf-8", errors="surrogateescape"))
    if has_git and _ignored(root, f"{plans.directory}/vibe-engine-plan-ignore-probe.md") == plans.git_tracked:
        raise ConfigError(f"{plans.directory}/ 的 Git 忽略规则与 git_tracked 冲突，请检查现有忽略规则。")


def validate_path(config: Config, path: Path, plans: DevelopmentPlans) -> None:
    root = config.root.resolve()
    directory = _directory(root, plans)
    parents = path.absolute().parents
    under_configured_path = any(
        parent / plans.directory in parents and parent.resolve() == root for parent in parents
    )
    if directory not in path.resolve().parents or not under_configured_path:
        raise ConfigError(f"开发计划必须写到仓库的 {plans.directory}/：{path}")


def validate_tracking(config: Config, path: Path, plans: DevelopmentPlans) -> None:
    root = config.root.resolve()
    if not in_work_tree(root):
        return
    relative = path.resolve().relative_to(root).as_posix()
    if not plans.git_tracked and _tracked(root, relative):
        raise ConfigError(f"开发计划已经被 Git 跟踪：{relative}。请将其移出索引。")
    if _ignored(root, relative) == plans.git_tracked:
        raise ConfigError(f"开发计划路径的 Git 忽略规则与 git_tracked 冲突：{relative}。请运行 `vibe-engine init` 检查。")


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
