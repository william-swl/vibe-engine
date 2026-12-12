from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from .messages import tr
from . import agents, baseline, detect, init_toml, loosening, onboarding
from .checks import mypy, tsc
from .checks.ruff import selector_covers
from .config import (
    DEFAULT_RUFF_SELECT,
    DOCSTRING_MODES,
    ON_EDIT_MODES,
    RECEIPT_MODES,
    SHELLCHECK_SEVERITIES,
    Command,
    Config,
    ConfigError,
    DevelopmentPlans,
    parse_config,
    tomllib,
)
from .files import all_files, discover, python_stubs, write_atomic
from .runner import collect_full

PYTHON_TEST = "preset:python-test-integrity"
JS_TEST = "preset:js-test-integrity"
SHARED_TEST = "preset:test-integrity"
COMMAND_OPTIONS = ("pytest", "eslint", "typecheck", "test")
GIT_MODES = {"off": "Off", "local": "Local merge", "pr": "GitHub PR (no direct pushes to base)"}
PLAN_MODES = {"off": "Off", "local": "Local only", "tracked": "Track in Git"}
RECEIPT_LABELS = {"changes": "When changed", "always": "Always", "never": "Never"}
SHELL_OPTIONAL = "check-set-e-suppressed"
RUFF_GROUPS = (
    ("python-basics", "Common errors (undefined names, mutable defaults, closures)", DEFAULT_RUFF_SELECT),
    ("python-exceptions", "Exception handling (empty or broad handlers)", ("E722", "S110", "S112", "BLE001")),
    ("python-debug", "Leftover breakpoints", ("T100",)),
    ("pytest-assertions", "pytest assertions", onboarding.PYTEST_RULES),
    ("python-annotations", "Function signature annotations", onboarding.ANNOTATIONS),
    ("python-async", "Blocking calls and unreferenced async tasks", ("ASYNC210", "ASYNC230", "ASYNC251", "RUF006")),
    ("python-request", "HTTP requests without timeouts or certificate checks", ("S113", "S501")),
    ("python-risky", "Unsafe evaluation, YAML or shell subprocess calls", ("S506", "S602", "S307")),
    ("python-modern", "Simplification and modernization", ("SIM", "UP")),
    ("python-complexity", "Function complexity", ("C901",)),
)
PRESETS = {
    "python-tests": PYTHON_TEST,
    "js-tests": JS_TEST,
    "js-debug": "preset:js-debugging",
    "js-any": "preset:js-explicit-any",
}


@dataclass(frozen=True)
class Option:
    key: str
    label: str
    active: bool
    recommended: bool = False
    locked: bool = False
    group: str = ""


def _covered(code: str, selectors: tuple[str, ...]) -> bool:
    return any(selector_covers(selector, code) for selector in selectors)


def _ruff_option(config: Config, key: str, label: str, codes: tuple[str, ...], recommended: bool) -> Option:
    selectors = (*(config.ruff_select or ()), *config.ruff_extend_select)
    active = config.ruff_enabled and all(_covered(code, selectors) for code in codes)
    other_selectors = tuple(item for item in selectors if item not in codes)
    inherited = all(_covered(code, other_selectors) for code in codes)
    if config.ruff_select is None:
        if key == "python-basics":
            return Option(key, tr("Common errors (existing Ruff settings)"), config.ruff_enabled, locked=True)
        label += tr(" (extend project Ruff settings)")
    partial = config.ruff_enabled and not active and any(_covered(code, selectors) for code in codes)
    return Option(key, label + (tr(" (partially enabled)") if partial else ""), active, recommended, active and inherited)


def _has_async(root: Path, files: list[str]) -> bool:
    for path in files:
        with (root / path).open(encoding="utf-8", errors="replace") as source:
            if any(re.match(r"\s*async\s+def\s+", line) for line in source):
                return True
    return False


def _modes(group: str, label: str, modes: dict[str, str], current: str) -> list[Option]:
    return [Option(f"{group}-{mode}", f"{label} · {tr(name)}", mode == current, group=group) for mode, name in modes.items()]


def pages(
    config: Config, candidates: dict[str, detect.Candidate], fresh: bool, explicit_mypy: bool,
    agent_override: tuple[str, ...] | None = None, plan_directory: str = DevelopmentPlans().directory,
    *, advanced: bool = False, preview: bool = False,
) -> list[tuple[str, list[Option]]]:
    found = discover(config)
    docstring_labels = {"allow": tr("Allow"), "public": tr("Public APIs only"), "ban": tr("Ban all")}
    docs_present = any(path.lower().endswith(".md") for path in all_files(config.root))
    docs_paths = ", ".join(config.docs.paths)
    result = [(tr("General rules"), [
        Option("commit_msg", tr("Check Git commit titles (Conventional Commits)"), config.init_commit_msg is True),
        Option("comment_ban", tr("Ban ordinary comments (comment_ban)"), config.comment_ban),
        Option("no_suppression", tr("Ban inline suppressions (no_suppression)"), config.no_suppression),
        *(Option(f"docstrings-{mode}", f"Docstring · {docstring_labels[mode]}", config.docstrings == mode, group="docstrings")
          for mode in DOCSTRING_MODES),
        Option("cycles", tr("Check circular imports (Python and JS/TS)"), config.import_cycles),
        Option("docs", tr("Check Markdown links") + (tr(" (Markdown detected)") if docs_present else ""), config.docs.enabled),
        Option("edit-docs", tr("Edit Markdown paths ({0})").format(docs_paths), False),
    ])]
    pytest = "pytest" in candidates
    typed = explicit_mypy or config.mypy.enabled or (detect.has_mypy_config(config.root) and not preview and bool(mypy.version(config)))
    python = found.get("python", [])
    if python or ("python" in config.languages and (python_stubs(config) or pytest)):
        recommends = {
            "python-exceptions": True,
            "python-debug": True,
            "pytest-assertions": pytest,
            "python-annotations": typed or config.comment_ban and config.docstrings == "public",
            "python-async": fresh and _has_async(config.root, python),
        }
        options = [_ruff_option(config, key, tr(label), codes, recommends.get(key, False)) for key, label, codes in RUFF_GROUPS]
        options += [
            Option("mypy", tr("Mypy type checks"), config.mypy.enabled, typed, explicit_mypy or (not typed and not config.mypy.command)),
            Option("python-tests", tr("Test integrity (pytest skip and xfail)"), _preset_active(config, PYTHON_TEST), pytest),
            _command_option(config, candidates, "pytest", tr("Include pytest command")),
        ]
        result.append(("Python", options))
    if found.get("shell"):
        enabled = config.shellcheck_enabled
        level = SHELLCHECK_SEVERITIES.index(config.shellcheck_severity)
        result.append(("Shell", [
            Option("shell-basics", tr("ShellCheck common errors (current level ") + config.shellcheck_severity + "）", enabled),
            Option("shell-info", tr("Include info-level issues"), enabled and level >= 2),
            Option("shell-style", tr("Include style issues"), enabled and level >= 3),
            Option("shell-errexit", tr("Check suppressed set -e"), enabled and SHELL_OPTIONAL in config.shellcheck_enable),
        ]))
    native = config.tsc.enabled or detect.native_tsc_available(config)
    if found.get("js") or "js" in config.languages and (native or any(name in candidates for name in ("test", "typecheck", "eslint"))):
        result.append(("JS / TS", _js_options(config, candidates, native, fresh)))
    if fresh and not advanced:
        core = [option for option in result[0][1] if option.key in {"no_suppression", "cycles", "docs"}]
        languages = result[1:]
        if len(languages) > 1:
            languages = [(tr("Language rules"), [
                replace(option, label=f"{title} · {option.label}") for title, options in languages for option in options
            ])]
        return [(tr("General rules"), core), *languages]
    workflow = config.git_workflow
    plans = config.development_plans
    plan_mode = ("tracked" if plans.git_tracked else "local") if plans else "off"
    result.append((tr("Project workflow"), [
        *_modes("git", tr("Git delivery"), GIT_MODES, workflow.mode),
        Option("edit-git", tr("Edit remote and base branch ({0}/{1})").format(workflow.remote, workflow.base), False),
        *_modes("plans", tr("Development plans"), PLAN_MODES, plan_mode),
        Option("edit-plans", tr("Edit plan directory ({0}/)").format(plans.directory if plans else plan_directory), False),
    ]))
    result.append((tr("Agent checks"), [
        *_modes("on-edit", tr("Check after edits (Claude Code only)"),
                {"off": "Off", "hard": "Hard rules only (default)", "all": "All static rules"}, config.hook_on_edit),
        Option("autofix", tr("Apply fixes before stopping (writes files)"), config.hook_autofix),
        *_modes("receipt", tr("Stop receipt"), {mode: RECEIPT_LABELS[mode] for mode in RECEIPT_MODES}, config.hook_receipt),
    ]))
    chosen_agents = agent_override if agent_override is not None else config.init_agents
    if chosen_agents is None:
        chosen_agents = agents.detect_agents(config.root)
    result.append((tr("Installation scope"), [
        *(Option(agent, tr("Install project hooks and skills for {0}").format(label), agent in chosen_agents, locked=agent_override is not None)
          for agent, label in ((agents.CLAUDE, "Claude Code"), (agents.CODEX, "Codex"))),
        Option("generate_ci", tr("Generate GitHub Actions workflow when missing"), config.init_generate_ci),
    ]))
    return result


def _js_options(config: Config, candidates: dict[str, detect.Candidate], native: bool, fresh: bool) -> list[Option]:
    script = _command_option(config, candidates, "typecheck", tr("Use project TypeScript check"))
    options = [_command_option(config, candidates, "eslint", tr("Use project ESLint"))]
    if native:
        custom = detect.has_custom_typecheck(config, candidates.get("typecheck"))
        options.append(Option("tsc", tr("TypeScript checks with line-level baseline"), config.tsc.enabled,
                              fresh and not custom, custom and not config.tsc.enabled))
        script = replace(script, recommended=script.recommended and not (config.tsc.enabled or (fresh and not custom)))
    return [
        *options, script,
        Option("js-tests", tr("Test integrity (only and skip)"), _preset_active(config, JS_TEST), "test" in candidates),
        Option("js-debug", tr("Leftover debugger and empty catch"), _preset_active(config, PRESETS["js-debug"]), True),
        Option("js-any", tr("Ban TypeScript as any"), _preset_active(config, PRESETS["js-any"])),
        _command_option(config, candidates, "test", tr("Include project test script")),
    ]


def _preset_active(config: Config, ref: str) -> bool:
    return ref in config.extends or (ref in (PYTHON_TEST, JS_TEST) and SHARED_TEST in config.extends)


def _can_remove(command: Command, candidate: detect.Candidate | None) -> bool:
    return (candidate is not None and command.name == candidate.name and command.run == candidate.run
            and command.files == candidate.files and not command.feature and not command.verify)


def _command_option(config: Config, candidates: dict[str, detect.Candidate], name: str, label: str) -> Option:
    candidate = candidates.get(name)
    configured = detect.configured_command(config, candidate) if candidate else None
    existing = configured or next((item for item in config.commands if item.name == name), None)
    if existing:
        lock = not _can_remove(existing, candidate)
        return Option(name, f"{label}（{existing.run}）", True, locked=lock)
    return Option(name, f"{label}（{candidate.run}）" if candidate else tr("{0} (not detected)").format(label), False, candidate is not None and name not in config.init_skip_commands, candidate is None)


def _option_lines(options: list[Option], cursor: int, selected: set[str]) -> list[tuple[str, str]]:
    lines = []
    for index, option in enumerate(options):
        focused = index == cursor
        checked = option.key in selected
        marker = ("(●)" if checked else "( )") if option.group else ("[x]" if checked else "[ ]")
        lock = tr(" · project managed or unavailable") if option.locked else ""
        style = ("reverse " if focused else "") + ("fg:ansibrightblack" if option.locked else "")
        lines.append((style, f"{'›' if focused else ' '} {marker} {option.label}{lock}"))
        lines.append(("", "\n"))
    return lines[:-1]


def _toggle_option(options: list[Option], cursor: int, selected: set[str]) -> None:
    option = options[cursor]
    if option.locked:
        return
    if option.group:
        selected.difference_update(item.key for item in options if item.group == option.group)
        selected.add(option.key)
    else:
        selected.symmetric_difference_update((option.key,))


def _choose(choices: list[tuple[str, list[Option]]], selected: set[str]) -> None:
    from prompt_toolkit.application import Application
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.formatted_text import FormattedText
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.layout import FormattedTextControl, HSplit, Layout, Window

    current = 0
    cursors = [0] * len(choices)
    keys = KeyBindings()

    def title() -> str:
        return tr("Project setup  {0}/{1}  {2}").format(current + 1, len(choices), choices[current][0])

    def options() -> FormattedText:
        return FormattedText(_option_lines(choices[current][1], cursors[current], selected))

    def help_text() -> str:
        action = tr("Next") if current + 1 < len(choices) else tr("Confirm")
        back = tr(" · Esc back") if current else ""
        return tr("↑↓ move · Space toggle · Enter {0}{1} · Ctrl+C cancel").format(action, back)

    @keys.add("up")
    @keys.add("down")
    def move(event: KeyPressEvent) -> None:
        step = -1 if event.key_sequence[-1].key == Keys.Up else 1
        cursors[current] = (cursors[current] + step) % len(choices[current][1])

    @keys.add(" ")
    def toggle(event: KeyPressEvent) -> None:
        _toggle_option(choices[current][1], cursors[current], selected)

    @keys.add("enter")
    def advance(event: KeyPressEvent) -> None:
        nonlocal current
        if current + 1 == len(choices):
            event.app.exit(result=None)
        else:
            current += 1

    @keys.add("escape", eager=True)
    def back(event: KeyPressEvent) -> None:
        nonlocal current
        current = max(0, current - 1)

    @keys.add("c-c")
    def cancel(event: KeyPressEvent) -> None:
        event.app.exit(exception=KeyboardInterrupt())

    listing = FormattedTextControl(options, focusable=True, get_cursor_position=lambda: Point(0, cursors[current]))
    layout = Layout(HSplit([
        Window(FormattedTextControl(title, style="bold"), height=1),
        Window(listing, wrap_lines=True, always_hide_cursor=True),
        Window(FormattedTextControl(help_text, style="bold"), height=2, wrap_lines=True),
    ]), focused_element=listing)
    app: Application[None] = Application(layout=layout, key_bindings=keys, full_screen=True)
    app.ttimeoutlen = 0.15
    app.run()


def select(
    text: str, config: Config, candidates: dict[str, detect.Candidate], *, fresh: bool, interactive: bool, explicit_mypy: bool,
    agent_override: tuple[str, ...] | None = None, advanced: bool = False, preview: bool = False,
) -> tuple[str, bool, list[str]]:
    if not (fresh or interactive):
        return text, True, onboarding.dependency_preview(config)
    plan_directory = tomllib.loads(text).get("development_plans", {}).get("directory", DevelopmentPlans().directory)
    choices = pages(config, candidates, fresh, explicit_mypy, agent_override, plan_directory, advanced=advanced, preview=preview)
    active = {option.key for _, options in choices for option in options if option.active}
    recommended = {option.key for _, options in choices for option in options
                   if option.recommended and (fresh or option.key in COMMAND_OPTIONS)}
    selected = active | recommended
    if explicit_mypy and any(option.key == "mypy" for _, options in choices for option in options):
        selected.add("mypy")
    if interactive and choices:
        _choose(choices, selected)
    changes = {option.key: option.key in selected for _, options in choices for option in options if (option.key in active) != (option.key in selected)}
    for _, options in choices:
        for option in options:
            if option.key in COMMAND_OPTIONS and option.key in recommended and option.key not in selected:
                changes[option.key] = False
    notes = [f"{tr('Enabled') if changes[option.key] else tr('Off')} {title} · {option.label}"
             for title, options in choices for option in options
             if option.key in changes and not option.key.startswith("edit-") and (not option.group or changes[option.key])]
    updated = _apply(text, config, candidates, changes)
    if any(agent in changes for agent in agents.AGENTS):
        updated = init_toml.set_key(updated, "init", "agents", [agent for agent in agents.AGENTS if agent in selected])
    updated = _workflow_settings(updated, config, selected, changes, plan_directory)
    planned = parse_config(updated, config.root)
    updated = onboarding.register_dependency_roots(updated, planned)
    dependencies = onboarding.dependency_preview(planned)
    if interactive:
        print("\n".join(dependencies))
    else:
        notes.extend(dependencies)
    return updated, "mypy" in selected or explicit_mypy, notes


def _ruff(text: str, config: Config, changes: dict[str, bool]) -> str:
    original_select = list(config.ruff_select or ())
    original_extra = list(config.ruff_extend_select)
    added = any(changes.get(key) for key, _, _ in RUFF_GROUPS)
    reset = added and not config.ruff_enabled
    select = [] if reset else list(original_select)
    extra = [] if reset else list(original_extra)
    for key, _, codes in RUFF_GROUPS:
        if key not in changes:
            continue
        if changes[key]:
            target = select if key == "python-basics" and config.ruff_select is not None else extra
            target.extend(code for code in codes if not _covered(code, tuple(select + extra)))
        else:
            select = [code for code in select if code not in codes]
            extra = [code for code in extra if code not in codes]
    if select != original_select:
        text = init_toml.set_key(text, "ruff", "select", select)
    if extra != original_extra:
        text = init_toml.set_key(text, "ruff", "extend_select", extra)
    if reset:
        text = init_toml.set_key(text, "ruff", "enabled", True)
    guides = {guide.rule for guide in config.guidance}
    for key, category in (("python-annotations", "ANN"), ("pytest-assertions", "PT")):
        if changes.get(key) and f"ruff:{category}" not in guides:
            guidance = json.dumps(onboarding.RULE_GUIDANCE[category], ensure_ascii=False)
            text = text.rstrip() + f'\n\n[[guidance]]\nrule = "ruff:{category}"\ninstead = {guidance}\n'
    return text


def _shell(text: str, config: Config, changes: dict[str, bool]) -> str:
    level = SHELLCHECK_SEVERITIES.index(config.shellcheck_severity)
    errexit = changes.get("shell-errexit")
    enabled = changes.get("shell-basics", config.shellcheck_enabled)
    if changes.get("shell-info") or changes.get("shell-style") or errexit:
        enabled = True
    reset = enabled and not config.shellcheck_enabled
    if reset or any(key in changes for key in ("shell-basics", "shell-info", "shell-style")):
        info = changes.get("shell-info", config.shellcheck_enabled and level >= 2)
        style = changes.get("shell-style", config.shellcheck_enabled and level >= 3)
        if changes.get("shell-info") is False and "shell-style" not in changes:
            style = False
        text = init_toml.set_key(text, "shellcheck", "enabled", enabled)
        if enabled:
            severity = "style" if style else "info" if info else "error" if level == 0 else "warning"
            text = init_toml.set_key(text, "shellcheck", "severity", severity)
    if errexit is not None or (reset and SHELL_OPTIONAL in config.shellcheck_enable):
        options = [name for name in config.shellcheck_enable if name != SHELL_OPTIONAL]
        if errexit:
            options.append(SHELL_OPTIONAL)
        text = init_toml.set_key(text, "shellcheck", "enable", options)
    return text


def _apply_presets(text: str, config: Config, changes: dict[str, bool]) -> str:
    refs = list(config.extends)
    if SHARED_TEST in refs and (changes.get("python-tests") is False or changes.get("js-tests") is False):
        index = refs.index(SHARED_TEST)
        refs[index:index + 1] = [ref for ref in (PYTHON_TEST, JS_TEST) if ref not in refs]
    for key, ref in PRESETS.items():
        if changes.get(key) is True and ref not in refs:
            refs.append(ref)
        elif changes.get(key) is False:
            refs = [item for item in refs if item != ref]
    if refs != list(config.extends):
        text = init_toml.set_key(text, "", "extends", refs)
    return text


def _apply_rule_options(text: str, changes: dict[str, bool]) -> str:
    for key in ("comment_ban", "no_suppression"):
        if key in changes:
            text = init_toml.set_key(text, "rules", key, changes[key])
    for mode in DOCSTRING_MODES:
        if changes.get(f"docstrings-{mode}"):
            text = init_toml.set_key(text, "rules", "docstrings", mode)
    if "cycles" in changes:
        text = init_toml.set_key(text, "rules", "import_cycles", "on" if changes["cycles"] else "off")
    return text


def _apply_commands(text: str, config: Config, candidates: dict[str, detect.Candidate], changes: dict[str, bool]) -> str:
    skipped = list(config.init_skip_commands)
    for name in COMMAND_OPTIONS:
        if changes.get(name) is True:
            skipped = [item for item in skipped if item != name]
        if changes.get(name) is False:
            if name not in skipped:
                skipped.append(name)
            candidate = candidates.get(name)
            command = detect.configured_command(config, candidate) if candidate else None
            if command and _can_remove(command, candidate):
                text = init_toml.remove_command(text, command.name)
    if tuple(skipped) != config.init_skip_commands:
        text = init_toml.set_key(text, "init", "skip_commands", skipped)
    return text


def _apply(text: str, config: Config, candidates: dict[str, detect.Candidate], changes: dict[str, bool]) -> str:
    text = _ruff(text, config, changes)
    text = _shell(text, config, changes)
    text = _apply_presets(text, config, changes)
    text = _apply_rule_options(text, changes)
    if "commit_msg" in changes:
        text = init_toml.set_key(text, "init", "commit_msg", changes["commit_msg"])
    if "mypy" in changes and ("mypy" in tomllib.loads(text) or not changes["mypy"]):
        text = init_toml.set_key(text, "mypy", "enabled", changes["mypy"])
    if "tsc" in changes:
        text = init_toml.set_key(text, "tsc", "enabled", changes["tsc"])
    text = _apply_commands(text, config, candidates, changes)
    for option, section, key in (("docs", "docs", "enabled"), ("autofix", "hook", "autofix"),
                                 ("generate_ci", "init", "generate_ci")):
        if option in changes:
            text = init_toml.set_key(text, section, key, changes[option])
    for group, key, modes in (("on-edit", "on_edit", ON_EDIT_MODES), ("receipt", "receipt", RECEIPT_MODES)):
        for mode in modes:
            if changes.get(f"{group}-{mode}"):
                text = init_toml.set_key(text, "hook", key, mode)
    return text


def _setting(label: str, current: str) -> str:
    return input(f"{label} [{current}]：").strip() or current


def _workflow_settings(text: str, config: Config, selected: set[str], changes: dict[str, bool], plan_directory: str) -> str:
    if {"docs", "edit-docs"} <= selected:
        paths = _setting(tr("Markdown paths (comma separated)"), ", ".join(config.docs.paths))
        text = init_toml.set_key(text, "docs", "paths", [path.strip() for path in paths.split(",")])
    for mode in GIT_MODES:
        if changes.get(f"git-{mode}"):
            text = init_toml.set_key(text, "git_workflow", "mode", mode)
    if "edit-git" in selected and "git-off" not in selected:
        for key, label, current in (("remote", tr("Git remote"), config.git_workflow.remote),
                                    ("base", tr("Base branch"), config.git_workflow.base)):
            text = init_toml.set_key(text, "git_workflow", key, _setting(label, current))
    for mode in PLAN_MODES:
        if changes.get(f"plans-{mode}"):
            text = init_toml.set_key(text, "development_plans", "enabled", mode != "off")
            if mode != "off":
                text = init_toml.set_key(text, "development_plans", "git_tracked", mode == "tracked")
    if "edit-plans" in selected and "plans-off" not in selected:
        text = init_toml.set_key(text, "development_plans", "directory", _setting(tr("Plan directory"), plan_directory))
    return text


def record_loosening(text: str, before: Config) -> str:
    removed = list(dict.fromkeys(loosening.diff(before, parse_config(text, before.root))))
    if not removed:
        return text
    print(tr("\nChecks to be relaxed:"), *(f"\n  {item}" for item in removed), sep="")
    why = input(tr("Reason for relaxing checks (Enter cancels): ")).strip()
    if not why:
        raise ConfigError(tr("Rule change cancelled."))
    for item in removed:
        text += f"\n[[loosened]]\nwhat = {json.dumps(item, ensure_ascii=False)}\nwhy = {json.dumps(why, ensure_ascii=False)}\ndate = {date.today().isoformat()}\n"
    return text


def save_changes(path: Path, original: str, text: str, before: Config, after: Config, record_baseline: bool) -> list[str]:
    stored = baseline.load(before.root) if record_baseline else None
    additions = None
    active = replace(before, ruff_enabled=after.ruff_enabled, ruff_select=after.ruff_select,
                     ruff_extend_select=after.ruff_extend_select, shellcheck_enabled=after.shellcheck_enabled,
                     shellcheck_enable=after.shellcheck_enable, shellcheck_severity=after.shellcheck_severity,
                     comment_ban=after.comment_ban, no_suppression=after.no_suppression, docstrings=after.docstrings,
                     import_cycles=after.import_cycles, mypy=after.mypy, tsc=after.tsc, docs=after.docs, extends=after.extends)
    new_tsc = after.tsc.enabled and not before.tsc.enabled
    if stored is not None and active != before:
        previous = collect_full(before, with_mypy=False, with_tsc=False)
        current = collect_full(after, with_mypy=after.mypy.enabled and not before.mypy.enabled, with_tsc=new_tsc)
        if previous.errors or current.errors:
            raise ConfigError(tr("Cannot extend the baseline for new rules: ") + "；".join([*previous.errors, *current.errors]))
        old = baseline.count(previous.violations)
        additions = baseline.count(current.violations) - old
        for key, amount in additions.items():
            stored[key] = min(stored[key], old[key]) + amount
    if init_toml.read_config_text(path) != original:
        raise ConfigError(tr("engine.toml changed during setup. Run init again."))
    write_atomic(path, text)
    if stored is None or additions is None:
        return []
    try:
        mypy_version = mypy.version(after) if after.mypy.enabled and not before.mypy.enabled else None
        tsc_version = tsc.version(after) if new_tsc else None
        baseline.save(before.root, stored, after.languages, after.shared_digests, after.shared_rule_names,
                      mypy_version=mypy_version, tsc_version=tsc_version)
    except OSError:
        if init_toml.read_config_text(path) == text:
            write_atomic(path, original)
        raise
    return [tr("Added {0} baseline entries for new rules.").format(sum(additions.values()))]
