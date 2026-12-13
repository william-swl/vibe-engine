from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import (
    __version__,
    agents,
    baseline,
    detect,
    development_plans,
    doctor,
    events,
    export,
    fixing,
    git_workflow,
    gitignore,
    hook,
    init_toml,
    init_wizard,
    install_state,
    migration,
    onboarding,
    rules_edit,
    rules_table,
    rules_verify,
    scaffold,
    staged,
    stats,
    ui,
    uninstall,
    verifying,
    webreport,
    worktree_deps,
)
from .checks import mypy, tsc
from .config import (
    BASELINE_NAME,
    CONFIG_NAME,
    DEFAULT_LANG,
    GATES,
    KNOWN_LANGUAGES,
    Config,
    ConfigError,
    find_root,
    load_config,
    parse_config,
)
from .files import git, in_work_tree, init_root, project_path
from .guard import run_guard
from .messages import LANGUAGE, tr
from .report import render
from .term import display_width
from .runner import Result, collect, collect_full, run_check

BROKEN_PIPE = 141

def _root(args: argparse.Namespace) -> Path:
    if args.root:
        return Path(args.root).resolve()
    commit = getattr(args, "command", None) == "check" and getattr(args, "gate", None) == "commit"
    locate = staged.find_root if commit else find_root
    found = locate(Path.cwd())
    if found is None:
        raise ConfigError(tr("No engine.toml found. Run vibe-engine init at the project root."))
    return found


def _record_commit(root: Path, result: Result) -> None:
    found = Counter(violation.rule for violation in result.new)
    found.update(f"command:{command.name}" for command in result.commands if not command.ok)
    events.record(root, {"agent": agents.command_source(), "session": "", "gate": "commit", "outcome": "pass" if result.ok else "block", "rules": dict(found)})


def _check(args: argparse.Namespace) -> int:
    root = _root(args)
    shown = None
    if args.gate == "commit":
        with staged.snapshot(root, None) as exported:
            if exported.error:
                raise ConfigError(exported.error)
            config = replace(exported.config, root=root) if exported.config else load_config(root)
            use_paths = config.git_workflow.changed_checks
            auto_pytest = any(command.selects_pytest and "commit" in command.gates for command in config.commands)
            changed = staged.command_paths(root, exported.tree) if use_paths or auto_pytest else None
            result = run_check(config, args.gate, source=exported.config, command_paths=changed if use_paths else None,
                               pytest_paths=changed if changed is not None and CONFIG_NAME not in changed else None,
                               commit_tree=exported.tree)
            if exported.config is not None:
                result.notices.insert(0, exported.notice())
                result.warnings += exported.warnings
                shown = exported.config
            _record_commit(root, result)
            if args.format == "json":
                data = export.build(shown or config, result, context=args.context, with_trend=args.trend, history_root=root)
    else:
        config = load_config(root)
        result = run_check(config, args.gate)
        if args.format == "json":
            data = export.build(config, result, context=args.context, with_trend=args.trend)
    if args.format == "json":
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(render(result, show_all=args.all, no_limit=args.no_limit, compact=agents.compact_output(args.verbose)))
    return 0 if result.ok else 1


def _validate_rules(rules: list[str]) -> None:
    if any(not rule.strip() for rule in rules):
        raise ConfigError(tr("--rule cannot be blank."))


def _baseline(args: argparse.Namespace) -> int:
    _validate_rules(args.rule)
    root = _root(args)
    with install_state.locked(root):
        return _write_baseline(args, root)


def _write_baseline(args: argparse.Namespace, root: Path) -> int:
    config = load_config(root)
    violations, errors, _ = collect(config)
    if errors:
        for error in errors:
            print(tr("Checker error: {0}").format(error), file=sys.stderr)
        return 1
    current = baseline.count(violations)
    existing = None if args.reset else baseline.load(config.root)

    def chosen(rule: str) -> bool:
        return any(rule.startswith(prefix) for prefix in args.rule)

    if args.rule:
        entries = Counter({key: amount for key, amount in (existing or {}).items() if not chosen(key[0])})
        entries.update({key: amount for key, amount in current.items() if chosen(key[0])})
    elif existing is None or args.reset:
        entries = current
    else:
        print(
            tr("Baseline exists. Use vibe-engine baseline --rule PREFIX for added rules or --reset to rebuild. CI checks unexplained growth."),
            file=sys.stderr,
        )
        return 1
    def records(prefix: str) -> bool:
        return not args.rule or any(prefix.startswith(rule) or rule.startswith(prefix) for rule in args.rule)

    mypy_version = mypy.version(config) if config.mypy.enabled and records(mypy.PREFIX) else None
    tsc_version = tsc.version(config) if config.tsc.enabled and records(tsc.PREFIX) else None
    recorded = install_state.InstallState.load(root)
    track = recorded is not None and (BASELINE_NAME in recorded.changes or not (root / BASELINE_NAME).exists())
    with recorded.track(BASELINE_NAME) if recorded and track else nullcontext():
        baseline.save(root, entries, config.languages, config.shared_digests, config.shared_rule_names,
                      mypy_version=mypy_version, tsc_version=tsc_version)
    print(tr("Saved {1} baseline entries in {0}.").format(BASELINE_NAME, sum(entries.values())))
    return 0


def _graph(args: argparse.Namespace) -> int:
    if args.depth < 1:
        raise ConfigError(tr("--depth must be at least 1"))
    collected = collect_full(load_config(_root(args)), graph_only=True)
    for note in [*collected.notices, *collected.errors]:
        print(note, file=sys.stderr)
    if collected.errors or collected.graph is None:
        return 1
    print(collected.graph.mermaid(args.depth, args.focus))
    return 0


def _guard(args: argparse.Namespace) -> int:
    ok, lines = run_guard(_root(args), args.base)
    print("\n".join(lines))
    return 0 if ok else 1


def _unproven_note(root: Path, name: str, has_example: bool) -> str:
    if has_example:
        return ""
    config = load_config(root)
    violations, _, _ = collect(config)
    found = [violation for violation in violations if violation.rule == name or violation.rule.startswith(name + ".")]
    if not found:
        lines = [tr("This rule matches no locations."), tr("Add a --bad example or run vibe-engine rules verify.")]
    else:
        lines = [tr("This rule matches {0} locations:").format(len(found))]
        lines += [f"    {violation.path}:{violation.line}" for violation in found[:3]]
    return "\n".join(lines)


def _ban(args: argparse.Namespace) -> int:
    root = _root(args)
    print(
        rules_edit.add_banned(
            root,
            args.api,
            args.why,
            args.instead,
            args.path,
            args.except_paths,
            args.lang,
            command=args.command_name,
            pattern=args.pattern,
            name=args.name,
            module=args.module,
            names=args.names,
            call=args.call,
            bad=args.bad,
            good=args.good,
            shared=args.shared,
        )
    )
    name = args.name if args.pattern else (args.command_name or args.module or args.call or args.api)
    events.record_command(root, "rule ban")
    note = _unproven_note(root, f"banned:{name}", bool(args.bad))
    if note:
        print(note)
    return 0


def _boundary(args: argparse.Namespace) -> int:
    root = _root(args)
    print(rules_edit.add_boundary(root, args.source, args.forbid, args.why, args.instead, args.lang, args.bad, args.good, args.shared))
    events.record_command(root, "rule boundary")
    note = _unproven_note(root, f"boundary:{args.source}", bool(args.bad))
    if note:
        print(note)
    return 0


def _rules(args: argparse.Namespace) -> int:
    if args.action == "verify":
        return _rules_verify(args)
    config = load_config(_root(args))
    rows = rules_table.build(config)
    render = {"text": rules_table.render_text, "md": rules_table.render_md, "json": rules_table.render_json}[args.format]
    print(render(rows))
    return 0


def _rules_verify(args: argparse.Namespace) -> int:
    config = load_config(_root(args))
    failures = rules_verify.verify(config)
    checked = sum(bool(item.bad or item.good) for item in config.banned)
    checked += sum(bool(item.bad or item.good) for item in config.boundaries)
    for failure in failures:
        print(tr("{0}: {1}").format(failure.rule, failure.message))
    print(tr("Rule examples: {0} rules, {1} failures, {2} without a bad example.").format(checked, len(failures), len(rules_verify.unproven(config))))
    return 1 if failures else 0


def _guide(args: argparse.Namespace) -> int:
    root = _root(args)
    print(rules_edit.add_guidance(root, args.rule, args.instead))
    events.record_command(root, "rule guide")
    return 0


def _report(args: argparse.Namespace) -> int:
    config = load_config(_root(args))
    target, data = webreport.write(config, args.output)
    summary = data["summary"]
    print(tr("Generated {0} ({1} findings, {2} new)").format(target, summary['total'], summary['new']))
    print(tr("Open in browser: {0}").format(target.as_uri()))
    return 0


def _fix(args: argparse.Namespace) -> int:
    _validate_rules(args.rule)
    config = load_config(_root(args))
    paths = [project_path(config.root, value) for value in args.path]
    before = run_check(config, "ci", with_commands=False, check_rules=False, with_mypy=False)
    if before.errors:
        print(render(before), file=sys.stderr)
        return 1
    report = fixing.apply(config, before.violations, args.rule, paths, args.dry_run)
    print("\n".join(report.lines))
    if args.dry_run or not report.attempted:
        return 0
    after = run_check(config, None, with_commands=False, with_mypy=False)
    if after.errors:
        print(render(after), file=sys.stderr)
        return 1
    before_fixes = baseline.count(fixing.selected_fixes(before.violations, args.rule, paths))
    after_fixes = baseline.count(fixing.selected_fixes(after.violations, args.rule, paths))
    remaining = sum((before_fixes & after_fixes).values())
    fixed = len(before.violations) - len(after.violations)
    print(tr("Findings after fixes: {0} → {1} ({2} removed), {3} new.").format(len(before.violations), len(after.violations), max(fixed, 0), len(after.new)))
    if remaining:
        print(tr("{0} fixes remain. Run vibe-engine check for details.").format(remaining))
    return 0 if after.ok else 1


def _commands(args: argparse.Namespace) -> int:
    print("\n".join(detect.run(load_config(_root(args)), args.apply, probe_timeout=args.probe_timeout)))
    return 0


def _ignore(args: argparse.Namespace) -> int:
    folder = Path(args.root).resolve() if args.root else Path.cwd()
    return gitignore.run(folder, apply=args.apply)


def _verify_needed(args: argparse.Namespace) -> int:
    if args.name is not None or args.add:
        raise ConfigError(tr("--needed cannot be combined with a command name or --add"))
    if args.run is not None or args.files or args.feature is not None:
        raise ConfigError(tr("--run, --files and --feature require --add"))
    print("\n".join(verifying.needed(load_config(_root(args)), args.path, verbose=args.verbose)))
    return 0


def _verify(args: argparse.Namespace) -> int:
    if args.needed:
        return _verify_needed(args)
    if args.path is not None:
        raise ConfigError(tr("--path requires --needed"))
    if args.name is None:
        raise ConfigError(tr("Specify a verification name or use --needed"))
    if not args.add and (args.run is not None or args.files or args.feature is not None):
        raise ConfigError(tr("--run, --files and --feature require --add"))
    root = _root(args)
    compact = agents.compact_output(args.verbose)
    if args.add:
        if not args.run:
            raise ConfigError(tr("--add requires --run"))
        lines = verifying.add(root, args.name, args.run, args.files, args.feature or "", compact=compact)
        ok = lines[0].startswith(tr("Added"))
    else:
        ok, lines = verifying.run(load_config(root), args.name, compact=compact)
    if ok:
        events.record_command(root, "verify")
    print("\n".join(line for line in lines if line))
    return 0 if ok else 1


def _doctor(args: argparse.Namespace) -> int:
    lines, ok = doctor.report(load_config(_root(args)))
    print("\n".join(lines))
    return 0 if ok else 1


def _agent_names(args: argparse.Namespace) -> tuple[str, ...] | None:
    try:
        return agents.parse_agents(args.agents)
    except ValueError as error:
        raise ConfigError(str(error)) from error


def _init(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve() if args.root else init_root(Path.cwd())
    names = _agent_names(args)
    scaffold.validate_install_spec(args.install_spec)
    if args.package and not args.with_mypy:
        raise ConfigError(tr("--package requires --with-mypy."))
    interactive = not args.dry_run and not args.yes and sys.stdin.isatty() and sys.stdout.isatty()
    activated = _activate_clone(args, root, names, interactive)
    return _run_init(args, root, names, interactive) if activated is None else activated


def _installation_notes(before: Config, after: Config, names: tuple[str, ...] | None, force: bool) -> list[str]:
    notes = []
    if before.git_workflow != after.git_workflow:
        policy = after.git_workflow
        if policy.mode == "off":
            notes.append(tr("Git workflow off. Remove the managed pre-push hook."))
        else:
            notes.append(tr("Git workflow: {0} · {1}/{2}. Install pre-push.").format(tr(init_wizard.GIT_MODES[policy.mode]), policy.remote, policy.base))
    if before.init_commit_msg != after.init_commit_msg:
        action = tr("Install") if after.init_commit_msg else tr("Remove the managed")
        notes.append(tr("Commit titles: {0} commit-msg hook.").format(action))
    if before.development_plans != after.development_plans:
        notes.append(tr("Development plans: {0}.").format(development_plans.preview_ignore(after)))
    if before.init_agents != after.init_agents:
        selected = ", ".join(scaffold.selected_agents(after, names)) or tr("None")
        notes.append(tr("Agents receiving hooks and skills: {0}.").format(selected))
    if before.init_generate_ci != after.init_generate_ci or force:
        ci_action = tr("Create or replace template") if force else tr("Create template if missing")
        notes.append(tr("CI: {0}.").format(ci_action if after.init_generate_ci else tr("Keep existing CI")))
    return notes


def _setup_summary(args: argparse.Namespace, config: Config, names: tuple[str, ...] | None,
                   *, activate: bool = False, pending: list[str] | None = None) -> None:
    fresh = not (config.root / CONFIG_NAME).is_file()
    mode = tr("Activate local hooks") if activate else tr("First setup") if fresh else tr("Reconfigure project")
    print(tr("Project  {0}").format(config.root), tr("Mode     {0}").format(mode), sep="\n")
    if not in_work_tree(config.root):
        print(scaffold.not_a_repository_note())
    print(tr("Files"))
    targets = scaffold.setup_targets(config, names, activate=activate, force=args.force,
                                     baseline_requested=args.baseline, ignores=fresh and not args.no_gitignore)
    for target in targets:
        print("  " + target)
    commands = [item.run for item in config.commands]
    if activate or args.no_commands or not (commands or pending):
        print(tr("No project commands will run."))
    else:
        for title, runs in ((tr("Configured commands"), commands), (tr("Commands pending trial"), pending)):
            if runs:
                print(title, *("  " + run for run in runs), sep="\n")
    if args.dry_run:
        if args.with_mypy:
            print("\n".join(onboarding.configure_mypy(config, explicit=True, package=args.package, preview=True,
                                                       record_baseline=args.baseline)))
        print(tr("Preview only. No changes made."), flush=True)


def _pending_commands(planned: Config, candidates: dict[str, detect.Candidate]) -> list[str]:
    return [item.run for item in candidates.values() if item.name != "mypy" and detect.suggested(planned, item)
            and detect.configured_command(planned, item) is None]


def _run_init(args: argparse.Namespace, root: Path, names: tuple[str, ...] | None, interactive: bool) -> int:
    path = root / CONFIG_NAME
    fresh = not path.is_file()
    text = scaffold.render_config(args.profile) if fresh else init_toml.read_config_text(path)
    config = parse_config(text, root)
    candidates = {item.name: item for item in detect.candidates(root)}

    def describe(planned: Config) -> tuple[list[str], list[str]]:
        commands = [] if args.no_commands else [item.run for item in planned.commands] + _pending_commands(planned, candidates)
        return _installation_notes(config, planned, names, args.force), commands

    outcome = init_wizard.select(
        text, config, candidates, fresh=fresh, interactive=interactive, explicit_mypy=args.with_mypy, agent_override=names,
        advanced=args.advanced, preview=args.dry_run, describe=describe,
    )
    updated, auto_mypy, notes = outcome.text, outcome.auto_mypy, outcome.notes
    planned = parse_config(updated, root)
    run_commands = not args.no_commands and (outcome.run_commands if interactive else True)
    pending = _pending_commands(planned, candidates)
    _setup_summary(args, planned, names, pending=pending)
    if args.dry_run:
        return 0
    with scaffold.installation(root) as state:
        original = install_state.snapshot(install_state.target(root, CONFIG_NAME))
        if (original is not None if fresh else original is None or original.text != text):
            raise ConfigError(tr("engine.toml changed during setup. Run init again."))
        if not fresh and updated != text:
            update_ignore = development_plans.updating_ignore(planned) if config.development_plans != planned.development_plans else nullcontext()
            with state.track(CONFIG_NAME, BASELINE_NAME), update_ignore:
                notes += init_wizard.save_changes(path, text, updated, config, planned, args.baseline)
        lines = scaffold.apply_init(
            state, args.install_spec, args.force, names, args.profile,
            with_mypy=args.with_mypy, package=args.package, config_text=updated,
            auto_mypy=auto_mypy and (fresh or interactive), mypy_baseline=args.baseline, import_ignores=not args.no_gitignore,
        )
        print("\n".join([*lines, *notes]), flush=True)
        if run_commands:
            print(tr("\nProject commands"), flush=True)
            with state.track(CONFIG_NAME):
                print("\n".join(detect.run(load_config(root), apply=True, probe_timeout=args.probe_timeout)))
        else:
            print(tr("\nSkipping project commands."))
        if args.baseline:
            with state.track(BASELINE_NAME):
                print(scaffold.record_existing_baseline(root))
        else:
            print(tr("\nNo baseline recorded: static rules stay advisory and Agent hooks will not block them. Run vibe-engine baseline to enforce them."))
        config = load_config(root)
        diagnostics = doctor.diagnose(config)
        lines, _ = doctor.report(config, data=diagnostics)
        print(tr("\nEnvironment diagnostics\n") + "\n".join(lines), flush=True)
        if onboarding.signature_checks_enabled(config):
            print(tr("To exclude tests from signature checks, set Ruff per-file-ignores for tests/** to [\"ANN001\", \"ANN201\"]."))
        with state.track(BASELINE_NAME):
            result = run_check(config, with_commands=run_commands)
    print(tr("\nInitial check\n") + render(result))
    gates_ready = all(gate["status"] in {"active", "configured", "skipped"} for gate in diagnostics["gates"].values())
    if result.ok and diagnostics["status"] == "ok" and not diagnostics["tasks"] and gates_ready:
        print(tr("Setup complete."))
    return 0 if result.ok else 1


def _set_up_outside_git(root: Path) -> bool:
    return (root / install_state.STATE).is_file() and not any(
        (root / name).exists() for name in (install_state.SHARED_HOOK, ".pre-commit-config.yaml"))


def _activate_clone(args: argparse.Namespace, root: Path, names: tuple[str, ...] | None, interactive: bool) -> int | None:
    if args.advanced or args.with_mypy or args.force or args.install_spec:
        return None
    if not (root / CONFIG_NAME).is_file() or not (root / ".git").exists():
        return None
    if (root / install_state.STATE).is_file() and doctor.commit_gate(root)["active"]:
        return None
    if _set_up_outside_git(root):
        return None
    if interactive and not ui.confirm(
        tr("Existing project. Activate local Git and agent hooks and check the environment?"), default=False,
    ):
        print(tr("Nothing changed. Run vibe-engine init --advanced to reconfigure."))
        return 0
    config = load_config(root)
    _setup_summary(args, config, names, activate=True)
    if args.dry_run:
        return 0
    lines = scaffold.activate_local(config, names)
    diagnostics, ok = doctor.report(config)
    print("\n".join([*lines, "", tr("Environment diagnostics"), *diagnostics]))
    return 0 if ok else 1


def _uninstall(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    root = Path(args.root) if args.root else next(
        (path for path in (cwd, *cwd.parents) if any((path / name).exists() for name in (CONFIG_NAME, install_state.STATE, ".git"))),
        cwd,
    )
    print("\n".join(uninstall.uninstall(root, apply=args.yes, purge=args.purge)))
    return 0


def _install_hooks(args: argparse.Namespace) -> int:
    print("\n".join(agents.install_user(_agent_names(args) or agents.AGENTS, args.dry_run)))
    return 0


def _hook_stop(args: argparse.Namespace) -> int:
    return hook.stop("" if sys.stdin.isatty() else sys.stdin.read())


def _hook_prompt(args: argparse.Namespace) -> int:
    return hook.prompt("" if sys.stdin.isatty() else sys.stdin.read())


def _hook_edit(args: argparse.Namespace) -> int:
    return hook.edit("" if sys.stdin.isatty() else sys.stdin.read())


def _hook_session(args: argparse.Namespace) -> int:
    return hook.session("" if sys.stdin.isatty() else sys.stdin.read())


def _hook_skill(args: argparse.Namespace) -> int:
    return hook.skill("" if sys.stdin.isatty() else sys.stdin.read())


def _hook_prepare(args: argparse.Namespace) -> int:
    return hook.prepare("" if sys.stdin.isatty() else sys.stdin.read())


def _deps_prepare(args: argparse.Namespace) -> int:
    root = _root(args)
    compact = agents.compact_output(args.verbose)
    started = time.monotonic()
    worktree_deps.prepare(root, compact=compact)
    if compact:
        print(tr("Dependencies ready ({0:.2f}s).").format(time.monotonic() - started))
    return 0


def _git_sync(args: argparse.Namespace) -> int:
    return git_workflow.sync(load_config(_root(args)))


def _git_start(args: argparse.Namespace) -> int:
    return git_workflow.start(load_config(_root(args)), args.branch, args.path, compact=agents.compact_output(args.verbose))


def _git_finish(args: argparse.Namespace) -> int:
    return git_workflow.finish(load_config(_root(args)), args.push, args.branch, retarget=args.retarget,
                               compact=agents.compact_output(args.verbose))


def _git_cleanup(args: argparse.Namespace) -> int:
    return git_workflow.cleanup(load_config(_root(args)), args.branch)


def _git_pre_push(args: argparse.Namespace) -> int:
    root = find_root(Path.cwd())
    return git_workflow.pre_push(load_config(root), args.remote, sys.stdin.read()) if root else 0


def _stats(args: argparse.Namespace) -> int:
    root = _root(args)
    recorded = events.load(root)
    if args.attention:
        found = stats.attention(load_config(root), recorded, by_agent=args.by_agent)
        print(json.dumps(found, ensure_ascii=False, indent=2) if args.json else stats.render_attention(found))
        return 0
    if args.by_agent:
        found = stats.activity(recorded)
        print(json.dumps(found, ensure_ascii=False, indent=2) if args.json else stats.render_activity(found))
        return 0
    if args.trial:
        found = stats.trial(load_config(root), recorded)
        print(json.dumps(found, ensure_ascii=False, indent=2) if args.json else stats.render_trial(found))
        return 0
    summary = stats.summarize(recorded)
    friction = stats.friction(recorded)
    has_friction = friction["edit_runs"] or friction["stop_runs"]
    if args.json:
        data = {**(summary or {}), "friction": friction} if has_friction else summary
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(stats.render(summary))
        if has_friction:
            print(stats.render_friction(friction, detailed=False))
    return 0


def _feedback(args: argparse.Namespace) -> int:
    root = _root(args)
    config = load_config(root)
    declared = rules_verify.diagnostic_ids(config)
    if not (any(args.rule in ids for ids in declared.values()) or args.rule.startswith(("engine:", "ruff:", "shellcheck:", "command:", "mypy:", "docs:", "frozen:"))):
        raise ConfigError(tr("Unknown rule {0}. Run vibe-engine rules to list available rules.").format(args.rule))
    events.record(root, {"kind": stats.FEEDBACK, "rule": args.rule, "false_positive": args.false_positive, "note": args.note})
    print(tr("Recorded feedback for {0}").format(args.rule) + (tr(" (false positive).") if args.false_positive else tr("{0}.").format("")))
    return 0


def _positive_seconds(value: str) -> int:
    try:
        seconds = int(value)
    except ValueError:
        seconds = 0
    if seconds <= 0:
        raise argparse.ArgumentTypeError(tr("Timeout must be a positive integer in seconds"))
    return seconds


class _MainHelp(argparse.RawDescriptionHelpFormatter):
    def add_argument(self, action: argparse.Action) -> None:
        if action.dest != "command":
            super().add_argument(action)


def _localize_help(text: str) -> str:
    prefix = tr("usage: ")
    if text.startswith("usage: "):
        text = prefix + text[len("usage: "):]
        remove = len("usage: ") - display_width(prefix)
        if remove > 0:
            usage, separator, rest = text.partition("\n\n")
            lines = usage.split("\n")
            for index in range(1, len(lines)):
                spaces = len(lines[index]) - len(lines[index].lstrip(" "))
                if spaces:
                    lines[index] = lines[index][min(remove, spaces):]
            text = "\n".join(lines) + separator + rest
    text = text.replace("\noptions:\n", "\n" + tr("options") + ":\n")
    text = text.replace("\noptional arguments:\n", "\n" + tr("options") + ":\n")
    text = text.replace("\npositional arguments:\n", "\n" + tr("positional arguments") + ":\n")
    return text


class _LocalizedParser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", _MainHelp)
        super().__init__(*args, **kwargs)
        for action in self._actions:
            if action.dest == "help":
                action.help = tr("show this help message and exit")

    def format_help(self) -> str:
        return _localize_help(super().format_help())

    def format_usage(self) -> str:
        return _localize_help(super().format_usage())


def _command_groups() -> tuple[tuple[str, tuple[str, ...]], ...]:
    return (
        (tr("Daily use"), ("init", "check", "fix", "verify", "doctor")),
        (tr("Rules and baselines"), ("rule", "rules", "baseline", "guard", "feedback")),
        (tr("Reports"), ("report", "stats", "graph", "commands")),
        (tr("Workflow and maintenance"), ("git", "deps", "install-hooks", "uninstall", "ignore")),
        (tr("Internal"), ("hook",)),
    )


def _command_overview(commands: argparse._SubParsersAction) -> str:
    summaries = {action.dest: action.help or "" for action in commands._choices_actions}
    groups = _command_groups()
    width = max(len(name) for _, names in groups for name in names)
    sections = []
    for title, names in groups:
        sections.append("\n".join([title, *(f"  {name.ljust(width)}  {summaries[name]}" for name in names)]))
    return "\n\n".join([*sections, tr("Run vibe-engine <command> --help for usage.")])


def build_parser() -> argparse.ArgumentParser:
    parser = _LocalizedParser(
        prog="vibe-engine", description=tr("Run consistent checks in every repository"),
        formatter_class=_MainHelp,
    )
    parser.add_argument("--version", action="version", version=__version__,
                        help=tr("show program's version number and exit"))
    shared = _LocalizedParser(add_help=False)
    shared.add_argument("--root", help=tr("Project root (look up engine.toml from the current directory)"))
    probe = _LocalizedParser(add_help=False)
    probe.add_argument("--probe-timeout", type=_positive_seconds, default=detect.VALIDATE_TIMEOUT, metavar="SECONDS",
                       help=tr("Trial timeout in seconds per command (default {0})").format(detect.VALIDATE_TIMEOUT))
    verbose = _LocalizedParser(add_help=False)
    verbose.add_argument("--verbose", action="store_true", help=tr("Show full output, including in agent sessions"))
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    deps = migration.register(commands, shared)
    deps.add_parser("prepare", parents=[shared, verbose], help=tr("Prepare dependencies for this worktree")).set_defaults(handler=_deps_prepare)

    check = commands.add_parser("check", parents=[shared, verbose], help=tr("Check for violations beyond the baseline"))
    check.add_argument("--gate", choices=GATES, help=tr("Run a gate. The hook gate runs quick checks. CI keeps the baseline read-only."))
    check.add_argument("--all", action="store_true", help=tr("Include baseline violations and remove the 60-line limit"))
    check.add_argument("--no-limit", action="store_true", help=tr("List every new finding without the 60-line limit"))
    check.add_argument("--format", choices=("text", "json"), default="text", help=tr("Use JSON for all violations, rule descriptions and source context"))
    check.add_argument("--context", type=int, default=export.DEFAULT_CONTEXT, help=tr("Source lines around each JSON finding (0 disables context)"))
    check.add_argument("--trend", action="store_true", help=tr("Include baseline history in JSON"))
    check.set_defaults(handler=_check)

    record = commands.add_parser("baseline", parents=[shared], help=tr("Record existing violations"))
    scope = record.add_mutually_exclusive_group()
    scope.add_argument("--rule", action="append", default=[], help=tr("Record this rule prefix only (repeatable)"))
    scope.add_argument("--reset", action="store_true", help=tr("Rebuild the entire baseline"))
    record.set_defaults(handler=_baseline)

    graph = commands.add_parser("graph", parents=[shared], help=tr("Print the import graph as Mermaid"))
    graph.add_argument("--depth", type=int, default=1, help=tr("Group by this many path segments (default 1)"))
    graph.add_argument("--focus", help=tr("Focus on a module or path and its direct dependencies and dependents"))
    graph.set_defaults(handler=_graph)

    guard = commands.add_parser("guard", parents=[shared], help=tr("Check baseline growth against a Git ref"))
    guard.add_argument("--base", required=True, help=tr("Base ref, e.g. origin/main"))
    guard.set_defaults(handler=_guard)

    workflow = commands.add_parser("git", help=tr("Manage branches, worktrees and delivery"))
    operations = workflow.add_subparsers(dest="operation", required=True)
    sync = operations.add_parser("sync", parents=[shared], help=tr("Fetch the base and fast-forward safely"))
    sync.set_defaults(handler=_git_sync)
    start = operations.add_parser("start", parents=[shared, verbose], help=tr("Sync the base and create a feature worktree"))
    start.add_argument("branch", help=tr("Feature branch name"))
    start.add_argument("--path", type=Path, help=tr("New worktree directory"))
    start.set_defaults(handler=_git_start)
    finish = operations.add_parser("finish", parents=[shared, verbose], help=tr("Validate and deliver the current branch"))
    finish.add_argument("branch", nargs="?", help=tr("Deliver a managed task from the main worktree"))
    finish.add_argument("--push", action="store_true", help=tr("Push validated commits and open or reuse a PR in PR mode"))
    finish.add_argument("--retarget", action="store_true", help=tr("Apply the current workflow to a task with no delivery record"))
    finish.set_defaults(handler=_git_finish)
    cleanup = operations.add_parser("cleanup", parents=[shared], help=tr("Verify delivery and clean up a managed worktree"))
    cleanup.add_argument("branch", help=tr("Delivered branch or manually removed task"))
    cleanup.set_defaults(handler=_git_cleanup)
    pre_push = operations.add_parser("pre-push", help=tr("Internal Git pre-push hook"))
    pre_push.add_argument("remote")
    pre_push.add_argument("url")
    pre_push.set_defaults(handler=_git_pre_push)

    rule = commands.add_parser("rule", help=tr("Turn a correction into a rule"))
    kinds = rule.add_subparsers(dest="kind", required=True)
    ban = kinds.add_parser("ban", parents=[shared], help=tr("Ban an API, command, import, call or pattern"))
    ban.add_argument("api", nargs="?", help=tr("Dotted Python name such as time.sleep or print"))
    ban.add_argument("--command", dest="command_name", help=tr("Shell command such as eval (use --lang shell)"))
    ban.add_argument("--pattern", help=tr("ast-grep pattern (use with --name)"))
    ban.add_argument("--name", help=tr("Rule name for --pattern, reported as banned:NAME"))
    ban.add_argument("--import", dest="module", help=tr("JS/TS module such as react (use --lang js)"))
    ban.add_argument("--names", action="append", help=tr("Limit the ban to named exports (repeatable)"))
    ban.add_argument("--call", help=tr("JS/TS function such as setTimeout (use --lang js)"))
    ban.add_argument("--why", required=True, help=tr("Problem caused by the banned usage"))
    ban.add_argument("--instead", required=True, help=tr("Recommended replacement and where to find it"))
    ban.add_argument("--lang", choices=KNOWN_LANGUAGES, default=DEFAULT_LANG, help=tr("Rule language"))
    ban.add_argument("--bad", default="", help=tr("Code that should trigger the rule"))
    ban.add_argument("--good", default="", help=tr("Code that should pass the rule"))
    ban.add_argument("--shared", help=tr("Write a shared rule file and extend it from this project"))
    ban.add_argument("--path", action="append", default=[], help=tr("Limit to project paths (repeatable)"))
    ban.add_argument("--except", dest="except_paths", action="append", default=[], help=tr("Exclude paths (repeatable)"))
    ban.set_defaults(handler=_ban)
    boundary = kinds.add_parser("boundary", parents=[shared], help=tr("Block dependency directions between modules"))
    boundary.add_argument("source", help=tr("Source module, e.g. app.ui"))
    boundary.add_argument("--forbid", action="append", required=True, help=tr("Forbidden import (repeatable)"))
    boundary.add_argument("--why", required=True, help=tr("Reason for restricting this dependency"))
    boundary.add_argument("--instead", required=True, help=tr("Layer to use instead"))
    boundary.add_argument("--shared", help=tr("Extend a shared rule file from this project"))
    boundary.add_argument("--bad", default="", help=tr("Example that must fail"))
    boundary.add_argument("--good", default="", help=tr("Example that must pass"))
    boundary.add_argument("--lang", choices=KNOWN_LANGUAGES, default=DEFAULT_LANG, help=tr("Rule language"))
    boundary.set_defaults(handler=_boundary)
    guide = kinds.add_parser("guide", parents=[shared], help=tr("Provide project guidance for an existing rule"))
    guide.add_argument("rule", help=tr("Rule or prefix such as ruff:BLE001"))
    guide.add_argument("--instead", required=True, help=tr("Project guidance for this diagnostic"))
    guide.set_defaults(handler=_guide)

    table = commands.add_parser("rules", parents=[shared], help=tr("List enforcement, counts and examples for project rules"))
    table.add_argument("action", nargs="?", choices=("verify",), help=tr("Verify each rule against its bad and good examples"))
    table.add_argument("--format", choices=("text", "md", "json"), default="text")
    table.set_defaults(handler=_rules)

    init = commands.add_parser("init", parents=[shared, probe], help=tr("Set up or update project checks"))
    init.add_argument("--install-spec", help=tr("Override the CI pip install source (default current PyPI version)"))
    init.add_argument("--force", action="store_true", help=tr("Replace an existing CI workflow"))
    init.add_argument("--advanced", action="store_true", help=tr("Include workflow, agent and installation settings"))
    init.add_argument("--profile", choices=scaffold.PROFILES, default="balanced", help=tr("Rule profile (balanced by default)"))
    base = init.add_mutually_exclusive_group()
    base.add_argument("--baseline", action="store_true", default=True, help=tr("Record existing violations after setup (default)"))
    base.add_argument("--no-baseline", dest="baseline", action="store_false", help=tr("Skip recording the baseline"))
    init.add_argument("--no-commands", action="store_true", help=tr("Skip project command trials and execution"))
    init.add_argument("--no-gitignore", action="store_true", help=tr("Skip importing common .gitignore rules on first setup"))
    init.add_argument("--yes", action="store_true", help=tr("Use recommended or saved settings without prompting"))
    init.add_argument("--agents", help=tr("Override the agent list, e.g. claude,codex"))
    init.add_argument("--with-mypy", action="store_true", help=tr("Enable Mypy and record existing findings, using uv if needed"))
    init.add_argument("--package", help=tr("Target uv workspace member for Mypy"))
    init.add_argument("--dry-run", action="store_true", help=tr("Preview setup without writing files or running project commands"))
    init.set_defaults(handler=_init)

    ignore = commands.add_parser("ignore", help=tr("Suggest .gitignore rules for untracked files"))
    ignore.add_argument("--root", help=tr("Path inside the Git worktree (defaults to the current directory)"))
    ignore.add_argument("--apply", action="store_true", help=tr("Write the proposed rules without prompting"))
    ignore.set_defaults(handler=_ignore)

    remove = commands.add_parser("uninstall", parents=[shared], help=tr("Preview removal of project integration"))
    remove.add_argument("--yes", action="store_true", help=tr("Apply removal"))
    remove.add_argument("--purge", action="store_true", help=tr("Also remove rules, baseline and feature map"))
    remove.set_defaults(handler=_uninstall)

    install = commands.add_parser("install-hooks", help=tr("Install user-level hooks for all projects"))
    install.add_argument("--agents", help=tr("Comma-separated agents (default claude,codex)"))
    install.add_argument("--dry-run", action="store_true", help=tr("Preview changes without writing files"))
    install.set_defaults(handler=_install_hooks)

    page = commands.add_parser("report", parents=[shared], help=tr("Generate a standalone HTML report"))
    page.add_argument("--output", help=tr("Output file (default {0}, excluded from Git)").format(webreport.DEFAULT_OUTPUT))
    page.set_defaults(handler=_report)

    fix = commands.add_parser("fix", parents=[shared], help=tr("Apply safe fixes and recheck"))
    fix.add_argument("--rule", action="append", default=[], help=tr("Fix this rule prefix only (repeatable)"))
    fix.add_argument("--path", action="append", default=[], help=tr("Project path. Use ./ or ../ from the current directory (repeatable)"))
    fix.add_argument("--dry-run", action="store_true", help=tr("Show commands without applying changes"))
    fix.set_defaults(handler=_fix)

    suggest = commands.add_parser(
        "commands", parents=[shared, probe], help=tr("Try project commands. Save them with --apply."),
        description=tr("Command trials run even without --apply. Only run this in trusted repositories."),
    )
    suggest.add_argument("--apply", action="store_true", help=tr("Save passing commands to engine.toml"))
    suggest.set_defaults(handler=_commands)

    prove = commands.add_parser("verify", parents=[shared, verbose], help=tr("Run a verification or list pending checks"))
    prove.add_argument("name", nargs="?", help=tr("Command name from engine.toml"))
    prove.add_argument("--needed", action="store_true", help=tr("List pending checks without running them"))
    prove.add_argument("--path", action="append", help=tr("Override Git changes with a file. Use ./ or ../ from the current directory."))
    prove.add_argument("--add", action="store_true", help=tr("Run and register a verification if successful"))
    prove.add_argument("--run", help=tr("Command to run with --add"))
    prove.add_argument("--files", nargs="+", action="extend", default=[], help=tr("Files requiring verification (glob)"))
    prove.add_argument("--feature", help=tr("Feature map label for --add"))
    prove.set_defaults(handler=_verify)

    note = commands.add_parser("feedback", parents=[shared], help=tr("Record feedback on a rule"))
    note.add_argument("rule", help=tr("Rule name such as banned:time.sleep"))
    note.add_argument("--false-positive", action="store_true", help=tr("Report a false positive"))
    note.add_argument("--note", default="", help=tr("Additional note"))
    note.set_defaults(handler=_feedback)

    health = commands.add_parser("doctor", parents=[shared], help=tr("Inspect languages, file counts and tools"))
    health.set_defaults(handler=_doctor)

    hooks = commands.add_parser("hook", help=tr("Internal agent hooks"))
    hook_events = hooks.add_subparsers(dest="event", required=True)
    stop = hook_events.add_parser("stop", help=tr("Check before the agent stops"))
    stop.set_defaults(handler=_hook_stop)
    editing = hook_events.add_parser("edit", help=tr("Check a file after an edit"))
    editing.set_defaults(handler=_hook_edit)
    opening = hook_events.add_parser("session", help=tr("Summarize rules at session start"))
    opening.set_defaults(handler=_hook_session)
    submit = hook_events.add_parser("prompt", help=tr("Record the initial state of this turn"))
    submit.set_defaults(handler=_hook_prompt)

    preparation = hook_events.add_parser("prepare", help=tr("Check the branch before editing"))
    preparation.set_defaults(handler=_hook_prepare)

    skill = hook_events.add_parser("skill", help=tr("Record a skill invocation"))
    skill.set_defaults(handler=_hook_skill)

    summary = commands.add_parser("stats", parents=[shared], help=tr("Report hook outcomes, fixes and output volume"))
    summary.add_argument("--json", action="store_true", help=tr("Output JSON"))
    summary.add_argument("--attention", action="store_true", help=tr("List rules that need review"))
    summary.add_argument("--by-agent", "--activity", action="store_true", help=tr("Show hook activity by gate, environment and agent"))
    summary.add_argument("--trial", action="store_true", help=tr("Evaluate the two-week trial criteria"))
    summary.set_defaults(handler=_stats)
    parser.epilog = _command_overview(commands)
    _language_option(parser)
    return parser


def _language_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ui-lang", choices=("en", "zh"), default=argparse.SUPPRESS, help=tr("Interface language"))
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                _language_option(child)


def _git_language(root: Path) -> str:
    home = Path.home()
    configured = os.environ.get("GIT_CONFIG_GLOBAL", "")
    global_config = Path(configured) if configured else home / ".gitconfig"
    xdg_root = Path(os.environ.get("XDG_CONFIG_HOME", str(home / ".config")))
    if not (any((path / ".git").exists() for path in (root, *root.parents))
            or global_config.is_file() or (xdg_root / "git/config").is_file()):
        return ""
    result = git(root, "config", "--get", "vibe-engine.language")
    return result.stdout.strip() if result.returncode == 0 else ""


def _language(argv: list[str]) -> str:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--root")
    parser.add_argument("--ui-lang", choices=("en", "zh"))
    flags, _ = parser.parse_known_args(argv)
    if flags.ui_lang:
        return flags.ui_lang
    env = os.environ.get("VIBE_ENGINE_UI_LANG", "").strip()
    if env:
        return "zh" if env == "zh" else "en"
    if "--version" in argv:
        return "en"
    value = _git_language(Path(flags.root or ".").resolve())
    if value:
        return "zh" if value == "zh" else "en"
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        locale = os.environ.get(name, "").strip()
        if locale:
            return "zh" if locale.lower().startswith("zh") else "en"
    return "en"


def _internal(args: argparse.Namespace | None) -> bool:
    return args is not None and (args.command == "hook" or getattr(args, "operation", None) == "pre-push")


def _discard_stdout() -> None:
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, sys.stdout.fileno())
    os.close(devnull)


def main(argv: list[str] | None = None) -> int:
    values = sys.argv[1:] if argv is None else argv
    token = LANGUAGE.set(_language(values))
    args = None
    try:
        args = build_parser().parse_args(values)
        code: int = args.handler(args)
        sys.stdout.flush()
        return code
    except ConfigError as error:
        print(tr("vibe-engine: {0}").format(error), file=sys.stderr)
        return 2
    except (EOFError, KeyboardInterrupt):
        print(tr("\nCancelled."), file=sys.stderr)
        return 130
    except BrokenPipeError:
        _discard_stdout()
        return BROKEN_PIPE
    except OSError as error:
        if _internal(args):
            raise
        detail = tr("{0}: {1}").format(error.filename, error.strerror) if error.filename and error.strerror else str(error)
        print(tr("vibe-engine: {0}").format(detail), file=sys.stderr)
        return 1
    finally:
        LANGUAGE.reset(token)


if __name__ == "__main__":
    sys.exit(main())
