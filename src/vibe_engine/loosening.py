from __future__ import annotations

from pathlib import Path

from . import freeze
from .config import (
    DOCSTRING_MODES,
    ON_EDIT_MODES,
    SHELLCHECK_SEVERITIES,
    BannedApi,
    Boundary,
    Command,
    Config,
    ConfigError,
    SharedReader,
    _read_shared,
    normalize_path_prefix,
    parse_config,
    repo_relative,
    under,
)
from .files import git


def _covers(prefixes: tuple[str, ...], path: str) -> bool:
    return any(under(normalize_path_prefix(path), prefix) for prefix in prefixes)


def _paths_narrower(before: tuple[str, ...], after: tuple[str, ...]) -> bool:
    return any(not _covers(after or (".",), prefix) for prefix in before or (".",))


def _excepts_wider(before: tuple[str, ...], after: tuple[str, ...]) -> bool:
    return any(not _covers(before, prefix) for prefix in after)


def _banned_key(item: BannedApi) -> tuple:
    return (item.lang, item.form, item.api, item.pattern)


def _covers_scope(after: BannedApi, before: BannedApi) -> bool:
    if after.syntax and after.syntax != before.syntax:
        return False
    return not _paths_narrower(before.paths, after.paths) and not _excepts_wider(before.except_paths, after.except_paths)


def _covers_names(after: BannedApi, before: BannedApi) -> bool:
    return not after.names or (bool(before.names) and set(before.names) <= set(after.names))


def _banned(before: Config, after: Config) -> list[str]:
    found = []
    now: dict[tuple, list[BannedApi]] = {}
    for item in after.banned:
        now.setdefault(_banned_key(item), []).append(item)
    for item in before.banned:
        same = now.get(_banned_key(item), [])
        if not same:
            label = f"banned:{item.api} 删除"
        elif any(_covers_scope(other, item) and _covers_names(other, item) for other in same):
            continue
        elif any(_covers_scope(other, item) for other in same):
            label = f"banned:{item.api} 禁止的名字减少"
        else:
            label = f"banned:{item.api} 作用范围收窄"
        if label not in found:
            found.append(label)
    return found


def _boundary(before: Config, after: Config) -> list[str]:
    found = []
    now: dict[tuple, list[Boundary]] = {}
    for item in after.boundaries:
        now.setdefault((item.lang, item.source), []).append(item)
    for item in before.boundaries:
        same = now.get((item.lang, item.source), [])
        if not same:
            found.append(f"boundary:{item.source} 删除")
        elif not any(set(item.forbidden) <= set(other.forbidden) for other in same):
            found.append(f"boundary:{item.source} 禁止项减少")
    return found


def _commands(before: Config, after: Config) -> list[str]:
    found = []
    now: dict[str, Command] = {item.name: item for item in after.commands}
    for item in before.commands:
        match = now.get(item.name)
        if match is None:
            found.append(f"command:{item.name} 删除")
            continue
        if not set(item.gates) <= set(match.gates):
            found.append(f"command:{item.name} 关卡减少")
        if item.run != match.run:
            found.append(f"command:{item.name} 更换命令")
        if match.timeout < item.timeout:
            found.append(f"command:{item.name} 缩短超时")
        if item.verify and not match.verify:
            found.append(f"command:{item.name} 关闭验证")
        if item.verify and "hook" not in item.gates and not item.defers_hook_evidence and match.defers_hook_evidence:
            found.append(f"command:{item.name} 收工不再要求验证记录")
        if match.files and (not item.files or not set(match.files) >= set(item.files)):
            found.append(f"command:{item.name} 限定了文件")
    return found


def _added(before: tuple[str, ...], after: tuple[str, ...], label: str) -> list[str]:
    return [f"{label} 增加 {value}" for value in after if value not in before]


PLANS_DISABLED = "development_plans.enabled 关闭"


def plan_config(before: Config | None, after: Config) -> Config:
    if before and before.development_plans and not after.development_plans and unrecorded([PLANS_DISABLED], before, after):
        return before
    return after


def _workflow_flags(before: Config, after: Config) -> list[str]:
    found = []
    if not before.git_workflow.changed_checks and after.git_workflow.changed_checks:
        found.append("git_workflow.changed_checks 启用按改动验证")
    if before.dependency_roots != after.dependency_roots:
        found.append("dependency_root 更换依赖准备策略")
    if before.development_plans:
        if not after.development_plans:
            found.append(PLANS_DISABLED)
        elif after.development_plans.git_tracked and not before.development_plans.git_tracked:
            found.append("development_plans.git_tracked 允许跟踪")
    return found


def _flags(before: Config, after: Config) -> list[str]:
    found = []
    for label, was, now in (
        ("rules.comment_ban", before.comment_ban, after.comment_ban),
        ("rules.no_suppression", before.no_suppression, after.no_suppression),
        ("rules.import_cycles", before.import_cycles, after.import_cycles),
        ("ruff.enabled", before.ruff_enabled, after.ruff_enabled),
        ("mypy.enabled", before.mypy.enabled, after.mypy.enabled),
        ("tsc.enabled", before.tsc.enabled, after.tsc.enabled),
        ("docs.enabled", before.docs.enabled, after.docs.enabled),
        ("git_workflow", before.git_workflow.mode != "off", after.git_workflow.mode != "off"),
        ("shellcheck.enabled", before.shellcheck_enabled, after.shellcheck_enabled),
    ):
        if was and not now:
            found.append(f"{label} 关闭")
    found += _workflow_flags(before, after)
    if ON_EDIT_MODES.index(after.hook_on_edit) < ON_EDIT_MODES.index(before.hook_on_edit):
        found.append("hook.on_edit 关闭" if after.hook_on_edit == "off" else "hook.on_edit 放宽为 hard")
    if DOCSTRING_MODES.index(after.docstrings) < DOCSTRING_MODES.index(before.docstrings):
        found.append(f"rules.docstrings 放宽为 {after.docstrings}")
    if SHELLCHECK_SEVERITIES.index(after.shellcheck_severity) < SHELLCHECK_SEVERITIES.index(before.shellcheck_severity):
        found.append(f"shellcheck.severity 调高为 {after.shellcheck_severity}")
    found += [f"shellcheck.enable 去掉 {name}" for name in before.shellcheck_enable if name not in after.shellcheck_enable]
    if before.ruff_select is not None and after.ruff_select is not None:
        found += [f"ruff.select 去掉 {code}" for code in before.ruff_select if code not in after.ruff_select]
    elif (before.ruff_select is None) != (after.ruff_select is None):
        found.append("ruff.select 在“用仓内配置”和显式列表之间切换")
    found += [f"ruff.extend_select 去掉 {code}" for code in before.ruff_extend_select if code not in after.ruff_extend_select]
    return found


def _source_roots(before: tuple[str, ...], after: tuple[str, ...]) -> list[str]:
    found = [f"source_roots 去掉 {root}" for root in dict.fromkeys(before) if root not in after]
    kept = tuple(root for root in dict.fromkeys(before) if root in after)
    positions = {root: after.index(root) for root in kept}
    if any(positions[left] > positions[right] and (under(left, right) or under(right, left))
           for index, left in enumerate(kept) for right in kept[index + 1:]):
        found.append("source_roots 调整搜索根")
    return found


def _scope(before: Config, after: Config) -> list[str]:
    found = _added(before.exclude, after.exclude, "exclude")
    found += _added(before.comment_exclude, after.comment_exclude, "rules.comment_exclude")
    found += _added(before.allow_comment_patterns, after.allow_comment_patterns, "rules.allow_comment_patterns")
    found += [f"paths 不再覆盖 {prefix}" for prefix in before.paths if not _covers(after.paths, prefix)]
    found += [f"languages 去掉 {name}" for name in before.languages if name not in after.languages]
    found += _source_roots(before.source_roots, after.source_roots)
    if before.mypy.enabled and after.mypy.enabled:
        if before.mypy.command != after.mypy.command:
            found.append("mypy.command 更换命令")
        if after.mypy.timeout < before.mypy.timeout:
            found.append("mypy.timeout 缩短")
        if not set(before.mypy.gates) <= set(after.mypy.gates):
            found.append("mypy.gates 关卡减少")
        found += [f"mypy.targets 不再覆盖 {target}" for target in before.mypy.targets if not after.mypy.covers(target)]
    found += _tsc_scope(before, after)
    if before.docs.enabled and after.docs.enabled:
        if before.docs.absolute == "ban" and after.docs.absolute != "ban":
            found.append("docs.absolute 放宽为 resolve")
        found += [f"docs.paths 不再覆盖 {prefix}" for prefix in before.docs.paths if not _covers(after.docs.paths, prefix)]
        found += _added(before.docs.exclude, after.docs.exclude, "docs.exclude")
    return found


def _tsc_scope(before: Config, after: Config) -> list[str]:
    if not (before.tsc.enabled and after.tsc.enabled):
        return []
    rules = (
        ("tsc.command 更换命令", before.tsc.command != after.tsc.command),
        ("tsc.project 更换项目", before.tsc.project != after.tsc.project),
        ("tsc.timeout 缩短", after.tsc.timeout < before.tsc.timeout),
        ("tsc.gates 关卡减少", not set(before.tsc.gates) <= set(after.tsc.gates)),
    )
    return [text for text, changed in rules if changed]


def _frozen(before: Config, after: Config) -> list[str]:
    current = freeze.active(after)
    found = set()
    for rule in freeze.active(before):
        for path in rule.paths:
            covered = any(
                any(freeze.covers(pattern, path) for pattern in item.paths)
                and (item.until is None or (rule.until is not None and item.until >= rule.until))
                for item in current
            )
            if not covered:
                found.add(f"frozen:{path} 缩小冻结范围或期限")
    return sorted(found)


def diff(before: Config, after: Config) -> list[str]:
    return [*_flags(before, after), *_scope(before, after), *_banned(before, after), *_boundary(before, after), *_frozen(before, after), *_commands(before, after)]


def unrecorded(items: list[str], before: Config | None, after: Config) -> list[str]:
    known = {(entry.what, entry.date) for entry in before.loosened} if before else set()
    recorded = {entry.what for entry in after.loosened if (entry.what, entry.date) not in known}
    return [item for item in items if item not in recorded]


def recorded(items: list[str], before: Config | None, after: Config) -> list[str]:
    return [item for item in items if item not in unrecorded(items, before, after)]


def git_show(root: Path, name: str, ref: str = "HEAD") -> str | None:
    finished = git(root, "show", f"{ref}:./{name}")
    return finished.stdout if finished.returncode == 0 else None


def reader_at(ref: str, saved: dict | None = None) -> SharedReader:
    def read(shared: str, root: Path) -> str | None:
        rel = repo_relative(shared, root)
        if rel is None:
            return _read_shared(shared, root)
        if saved is not None and rel in saved:
            return saved[rel]
        return git_show(root, rel, ref)

    return read


def config_from(text: str | None, root: Path, reader: SharedReader | None = None) -> Config | None:
    if text is None:
        return None
    try:
        return parse_config(text, root, reader)
    except ConfigError:
        return None
