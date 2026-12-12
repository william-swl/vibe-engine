from __future__ import annotations

from collections import Counter
from pathlib import Path

from .messages import tr
from . import baseline, development_plans, freeze, loosening
from .checks import mypy, tsc
from .checks.doclinks import ABSOLUTE, LINK
from .checks.ruff import selector_covers
from .checks.shared import COMMENT_BAN, DOCSTRING_BAN, NO_SUPPRESSION
from .config import (
    BASELINE_NAME,
    CONFIG_NAME,
    DOCSTRING_MODES,
    IMPORT_CYCLE,
    SHELLCHECK_SEVERITIES,
    Config,
    ConfigError,
    language_of,
    load_config,
    parse_config,
)
from .files import git
from .modules import matches

TRACKED_TOOLS = ("ruff", "shellcheck", "ast-grep", "vibe-engine", "mypy", "tsc")
ENGINE_TOOLS = ("vibe-engine", "ast-grep")
OWN_TOOLS = ("ruff", "shellcheck", "mypy", "tsc")
LINTER_CONFIGS = ("pyproject.toml", "ruff.toml", ".ruff.toml", ".shellcheckrc", "shellcheckrc", "mypy.ini", ".mypy.ini", "setup.cfg", "tsconfig.json")


def tool_config(path: str, *configs: Config | None) -> bool:
    name = Path(path).name
    return (name in LINTER_CONFIGS or (name.startswith("tsconfig.") and name.endswith(".json"))
            or any(config and config.tsc.enabled and config.tsc.project == path for config in configs))


def _show(root: Path, ref: str, name: str) -> str | None:
    shown = git(root, "show", f"{ref}:./{name}")
    return shown.stdout if shown.returncode == 0 else None


def _config_at(root: Path, commit: str) -> Config | None:
    config_text = _show(root, commit, CONFIG_NAME)
    if config_text is None:
        return None
    try:
        return parse_config(config_text, root, loosening.reader_at(commit))
    except ConfigError:
        return None


def _may_grow(rule: str, before: Config | None, after: Config, upgraded: set[str]) -> bool:
    if before is None:
        return False
    kind, _, name = rule.partition(":")
    if kind in OWN_TOOLS:
        if kind in upgraded:
            return True
    elif upgraded.intersection(ENGINE_TOOLS):
        return True
    for ref, rules in after.shared_rule_names.items():
        if f"{baseline.SHARED_PREFIX}{ref}" in upgraded and any(
            rule == shared_rule or (kind == "banned" and rule.startswith(shared_rule + "."))
            for shared_rule in rules
        ):
            return True
    if kind == "boundary":
        return _boundary_expanded(name, before, after)
    if kind in OWN_TOOLS:
        return _tool_rule_tightened(kind, name, before, after)
    return _engine_rule_tightened(rule, before, after)


def _engine_rule_tightened(rule: str, before: Config, after: Config) -> bool:
    if rule in (LINK, ABSOLUTE):
        newly_enabled = not before.docs.enabled
        stricter = rule == ABSOLUTE and before.docs.absolute == "resolve" and after.docs.absolute == "ban"
        return after.docs.enabled and (newly_enabled or stricter)
    if rule == IMPORT_CYCLE:
        return after.import_cycles and not before.import_cycles
    if rule == DOCSTRING_BAN:
        return DOCSTRING_MODES.index(after.docstrings) > DOCSTRING_MODES.index(before.docstrings)
    if rule == COMMENT_BAN:
        narrower = set(before.comment_exclude) - set(after.comment_exclude) or set(before.allow_comment_patterns) - set(
            after.allow_comment_patterns
        )
        return (after.comment_ban and not before.comment_ban) or bool(narrower)
    if rule == NO_SUPPRESSION:
        return after.no_suppression and not before.no_suppression
    return False


def _boundary_expanded(name: str, before: Config, after: Config) -> bool:
    for boundary in after.boundaries:
        if boundary.source != name:
            continue
        previous_targets = [
            target for old in before.boundaries if (old.lang, old.source) == (boundary.lang, name) for target in old.forbidden
        ]
        if any(not any(matches(target, old) for old in previous_targets) for target in boundary.forbidden):
            return True
    return False


def _tool_rule_tightened(kind: str, name: str, before: Config, after: Config) -> bool:
    if kind == "mypy":
        return after.mypy.enabled and not before.mypy.enabled
    if kind == "tsc":
        return after.tsc.enabled and not before.tsc.enabled
    if kind == "shellcheck":
        stricter = SHELLCHECK_SEVERITIES.index(after.shellcheck_severity) > SHELLCHECK_SEVERITIES.index(before.shellcheck_severity)
        optional = {"check-set-e-suppressed": {"SC2310", "SC2311"}}
        added = set(after.shellcheck_enable) - set(before.shellcheck_enable)
        return (after.shellcheck_enabled and not before.shellcheck_enabled) or stricter or any(name in optional.get(item, ()) for item in added)
    if kind == "ruff":
        if after.ruff_enabled and not before.ruff_enabled:
            return True
        if after.ruff_select is None and before.ruff_select is not None:
            return True
        old_selectors = (*before.ruff_extend_select, *(before.ruff_select or ()))
        new_selectors = (*after.ruff_extend_select, *(after.ruff_select or ()))
        was_selected = any(selector_covers(selector, name) for selector in old_selectors)
        return not was_selected and any(selector_covers(selector, name) for selector in new_selectors)
    return False


def _banned_coverage(config: Config, name: str, path: str) -> set[tuple]:
    language = language_of(path)
    covering = set()
    for item in config.banned:
        if item.lang != language or not item.applies_to(path):
            continue
        if item.syntax == "typescript" and not path.endswith((".ts", ".tsx", ".mts", ".cts")):
            continue
        if item.form == "import" and item.names:
            matches = any(name == f"{item.api}.{member}" for member in item.names)
        else:
            matches = name == item.api
        if matches:
            covering.add(loosening._banned_key(item))
    return covering


def _totals(entries: Counter, scope: Config | None, *, after: Config | None = None) -> Counter:
    totals: Counter = Counter()
    for (rule, path, fingerprint), amount in entries.items():
        if scope is not None:
            if rule in (LINK, ABSOLUTE):
                in_scope = scope.docs.covers(path)
            elif rule.startswith("mypy:"):
                in_scope = scope.mypy.enabled and scope.mypy.covers(path) and scope.in_paths(path)
            elif rule.startswith(tsc.PREFIX):
                in_scope = scope.tsc.enabled and scope.in_scope(path)
            else:
                in_scope = scope.in_scope(path)
            if not in_scope:
                continue
            kind, _, name = rule.partition(":")
            if after is not None and kind == "banned" and not _banned_coverage(after, name, path) <= _banned_coverage(scope, name, path):
                continue
        totals[(rule, fingerprint)] += amount
    return totals


def _tool_upgrades(root: Path, base_text: str | None, before: Config | None, after: Config) -> tuple[set[str], list[str]]:
    head_path = root / BASELINE_NAME
    head_text = head_path.read_text(encoding="utf-8") if head_path.is_file() else None
    was, now = baseline.recorded_tools(base_text), baseline.recorded_tools(head_text)
    changed_tools = {tool for tool in TRACKED_TOOLS if now.get(tool) and was.get(tool) != now.get(tool)}
    actual = baseline.tool_versions(after.languages) if changed_tools else {}
    for name, enabled, version in (("mypy", after.mypy.enabled, mypy.version), ("tsc", after.tsc.enabled, tsc.version)):
        if name in changed_tools and enabled and (current := version(after)):
            actual[name] = current
    upgraded = {tool for tool in changed_tools if now[tool] == actual.get(tool)}
    mismatches = [
        tr("Baseline tool {0} version {1} differs from installed version {2}.").format(tool, now[tool], actual.get(tool) or tr("unknown version"))
        for tool in sorted(changed_tools - upgraded)
    ]
    previous_shared = dict(before.shared_digests) if before is not None else {}
    for shared_ref, digest in after.shared_digests:
        key = f"{baseline.SHARED_PREFIX}{shared_ref}"
        if now.get(key) == digest and was.get(key) != digest and previous_shared.get(shared_ref) != digest:
            upgraded.add(key)
    return upgraded, mismatches


def _baseline_growth(
    base_text: str | None, base: Counter[tuple[str, str, str]], head: Counter[tuple[str, str, str]],
    before: Config | None, after: Config, upgraded: set[str],
) -> list[str]:
    old = _totals(base, None)
    grown = []
    for (rule, fingerprint), amount in sorted(_totals(head, before, after=after).items()):
        previous = old.get((rule, fingerprint), 0)
        if base_text is not None and amount > previous and not _may_grow(rule, before, after, upgraded):
            grown.append(tr("[{0}] {1} → {2} findings: {3}").format(rule, previous, amount, fingerprint))
    return grown


def _unrecorded_loosening(base_text: str | None, before: Config | None, after: Config) -> list[str]:
    items = loosening.diff(before, after) if before else []
    gone = [
        f"{name} removed"
        for names in baseline.recorded_shared_rules(base_text).values()
        for name in names
        if name not in after.active_rule_names and f"{name} removed" not in items
    ]
    return loosening.unrecorded([*items, *gone], before, after) if before else []


def run_guard(root: Path, ref: str) -> tuple[bool, list[str]]:
    resolved = git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")
    if resolved.returncode == 127:
        return False, [resolved.stderr]
    if resolved.returncode != 0:
        return False, [tr("Unknown base {0}. Use fetch-depth: 0 in CI.").format(ref)]
    after = load_config(root)
    commit = resolved.stdout.strip()
    before = _config_at(root, commit)
    configs = (before, after) if before is not None else (after,)
    lines: list[str] = []
    tracked = git(root, "diff", "--name-only", "--no-renames", "--relative", "-z", commit, "--", ".")
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", ".")
    if tracked.returncode or untracked.returncode:
        return False, [tr("Cannot compare changes against {0}: {1}").format(ref, tracked.stderr or untracked.stderr)]
    paths = {path for path in (*tracked.stdout.split("\0"), *untracked.stdout.split("\0")) if path}
    if any(freeze.active(config) for config in configs):
        lines.extend(tr("[{0}] {1} changed since {2}. {3}").format(row.rule, row.path, ref, row.message) for row in freeze.violations(paths, *configs))
    plans = development_plans.violations(loosening.plan_config(before, after), paths)
    lines.extend(tr("{0}: {1}").format(f"[{row.rule}] {row.path}", row.message) for row in plans)
    base_text = _show(root, commit, BASELINE_NAME)
    current = baseline.load(root)
    if base_text is not None and current is None:
        return False, [*lines, tr("{0} missing relative to {1}. Restore it.").format(BASELINE_NAME, ref)]
    head = current or Counter()
    base = baseline.parse(base_text) if base_text is not None else Counter()
    upgraded, mismatches = _tool_upgrades(root, base_text, before, after)
    lines.extend(mismatches)
    grown = _baseline_growth(base_text, base, head, before, after, upgraded)
    slack = _unrecorded_loosening(base_text, before, after)
    if grown:
        lines += [tr("Baseline grew by {1} entries since {0}. Fix the findings instead of adding them to the baseline.").format(ref, len(grown)), *grown]
    if slack:
        lines += [
            tr("{1} checks relaxed since {0} without a [[loosened]] record. Copy the following text to what and supply why and date:").format(ref, len(slack)),
            *[f"  {item}" for item in slack],
        ]
    changed = sorted(path for path in paths if tool_config(path, before, after))
    notices = [tr("Review changes to tools {0} since {1} for scope and strictness.").format(path, ref) for path in changed]
    if lines:
        return False, [*lines, *notices]
    if base_text is None:
        return True, [tr("No baseline at {0}. Initial setup accepted.").format(ref), *notices]
    return True, [tr("No baseline growth or unrecorded relaxation since {0}.").format(ref), *notices]
