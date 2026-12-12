from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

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
from .files import init_root, project_path
from .guard import run_guard
from .report import render
from .runner import Result, collect, collect_full, run_check


def _root(args: argparse.Namespace) -> Path:
    if args.root:
        return Path(args.root).resolve()
    commit = getattr(args, "command", None) == "check" and getattr(args, "gate", None) == "commit"
    locate = staged.find_root if commit else find_root
    found = locate(Path.cwd())
    if found is None:
        raise ConfigError("找不到 engine.toml。先在仓库根目录运行 `vibe-engine init`。")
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
        print(render(result, show_all=args.all, compact=agents.compact_output(args.verbose)))
    return 0 if result.ok else 1


def _validate_rules(rules: list[str]) -> None:
    if any(not rule.strip() for rule in rules):
        raise ConfigError("--rule 不能为空")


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
            print(f"检查器出错：{error}", file=sys.stderr)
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
            "基线已存在，而基线只能收紧（`vibe-engine check` 会自动收紧）。\n"
            "新加的规则有存量：`vibe-engine baseline --rule <规则前缀>`。\n"
            "确实要整体重建：`vibe-engine baseline --reset`，CI 的 `vibe-engine guard` 会拦截无理由的增长。",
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
    print(f"基线已写入 {BASELINE_NAME}：共 {sum(entries.values())} 处存量违规。")
    return 0


def _graph(args: argparse.Namespace) -> int:
    if args.depth < 1:
        raise ConfigError("--depth 至少为 1")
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
    lines = [f"这条规则现在命中 {len(found)} 处" + ("：" if found else "。")]
    lines += [f"    {violation.path}:{violation.line}" for violation in found[:3]]
    if not found:
        lines.append("它还没有被证明能命中：加 --bad '<应当被拦的代码>' 再运行一次，或用 `vibe-engine rules verify` 检查。")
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
        print(f"{failure.rule}：{failure.message}")
    print(f"规则自检：{checked} 条带示例的规则，{len(failures)} 处失败；{len(rules_verify.unproven(config))} 条规则还没有 bad 示例。")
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
    print(f"已生成 {target}（违规 {summary['total']} 处，其中新增 {summary['new']} 处）")
    print(f"用浏览器打开：{target.as_uri()}")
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
    print(f"自动修复后：违规 {len(before.violations)} → {len(after.violations)} 处（少了 {max(fixed, 0)} 处），新增违规 {len(after.new)} 处。")
    if remaining:
        print(f"还有 {remaining} 处可自动修复的没有改掉，运行 `vibe-engine check` 看原因。")
    return 0 if after.ok else 1


def _commands(args: argparse.Namespace) -> int:
    print("\n".join(detect.run(load_config(_root(args)), args.apply, probe_timeout=args.probe_timeout)))
    return 0


def _ignore(args: argparse.Namespace) -> int:
    folder = Path(args.root).resolve() if args.root else Path.cwd()
    return gitignore.run(folder, apply=args.apply, preference=args.lang)


def _verify_needed(args: argparse.Namespace) -> int:
    if args.name is not None or args.add:
        raise ConfigError("--needed 不能与命令名或 --add 同时使用")
    if args.run is not None or args.files or args.feature is not None:
        raise ConfigError("--run、--files、--feature 仅用于 --add")
    print("\n".join(verifying.needed(load_config(_root(args)), args.path, verbose=args.verbose)))
    return 0


def _verify(args: argparse.Namespace) -> int:
    if args.needed:
        return _verify_needed(args)
    if args.path is not None:
        raise ConfigError("--path 只能与 --needed 同时使用")
    if args.name is None:
        raise ConfigError("verify 需要命令名，或使用 --needed 查询待验证命令")
    if not args.add and (args.run is not None or args.files or args.feature is not None):
        raise ConfigError("--run、--files、--feature 仅用于 --add")
    root = _root(args)
    compact = agents.compact_output(args.verbose)
    if args.add:
        if not args.run:
            raise ConfigError("--add 要同时写 --run")
        lines = verifying.add(root, args.name, args.run, args.files, args.feature or "", compact=compact)
        ok = lines[0].startswith("已加入")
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
    if (args.dry_run or args.package) and not args.with_mypy:
        raise ConfigError("--dry-run 和 --package 需要配合 --with-mypy。")
    if args.dry_run:
        print("\n".join(scaffold.init(root, args.install_spec, args.force, names, args.profile, with_mypy=True, package=args.package, dry_run=True)))
        return 0
    interactive = not args.yes and sys.stdin.isatty() and sys.stdout.isatty()
    try:
        activated = _activate_clone(args, root, names, interactive)
        return _run_init(args, root, names, interactive) if activated is None else activated
    except (EOFError, KeyboardInterrupt):
        print("\n已取消接入。", file=sys.stderr)
        return 130


def _confirm_installation(before: Config, after: Config, names: tuple[str, ...] | None, force: bool) -> bool:
    notes = []
    if before.git_workflow != after.git_workflow:
        policy = after.git_workflow
        if policy.mode == "off":
            notes.append("Git 工作流：关闭。撤销仍由引擎管理的 pre-push 钩子。")
        else:
            notes.append(f"Git 工作流：{init_wizard.GIT_MODES[policy.mode]} · {policy.remote}/{policy.base}。接入 pre-push 钩子。")
    if before.init_commit_msg != after.init_commit_msg:
        action = "接入" if after.init_commit_msg else "撤销仍由引擎管理的"
        notes.append(f"提交标题校验：{action} commit-msg 钩子。")
    if before.development_plans != after.development_plans:
        notes.append("开发计划：" + development_plans.preview_ignore(after) + "。")
    if before.init_agents != after.init_agents:
        selected = ", ".join(scaffold.selected_agents(after, names)) or "无"
        notes.append(f"接入项目钩子和 Skill 的 Agent：{selected}。")
    if before.init_generate_ci != after.init_generate_ci or force:
        ci_action = "生成或覆盖模板" if force else "缺少时生成模板"
        notes.append("CI：" + (ci_action if after.init_generate_ci else "沿用已有 CI") + "。")
    if not notes:
        return True
    print("\n安装变更", *(f"\n  {line}" for line in notes), sep="")
    return input("应用以上安装变更？[y/N] ").strip().lower() in ("y", "yes")


def _run_init(args: argparse.Namespace, root: Path, names: tuple[str, ...] | None, interactive: bool) -> int:
    path = root / CONFIG_NAME
    fresh = not path.is_file()
    text = scaffold.render_config(args.profile) if fresh else init_toml.read_config_text(path)
    config = parse_config(text, root)
    candidates = {item.name: item for item in detect.candidates(root)}
    updated, auto_mypy, notes = init_wizard.select(
        text, config, candidates, fresh=fresh, interactive=interactive, explicit_mypy=args.with_mypy, agent_override=names,
        advanced=args.advanced,
    )
    if not fresh and updated != text:
        updated = init_wizard.record_loosening(updated, config)
    planned = parse_config(updated, root)
    if interactive and not _confirm_installation(config, planned, names, args.force):
        print("已取消接入。")
        return 130
    run_commands = not args.no_commands
    pending = [item.run for item in candidates.values() if item.name != "mypy" and detect.suggested(planned, item)
               and detect.configured_command(planned, item) is None]
    runs = list(dict.fromkeys([*(item.run for item in planned.commands), *pending]))
    if interactive and run_commands and runs:
        print("\n接入会执行以下仓库命令：", *(f"\n  {run}" for run in runs), sep="")
        run_commands = input("在信任的仓库中执行这些命令？[y/N] ").strip().lower() in ("y", "yes")
    with scaffold.installation(root) as state:
        original = install_state.snapshot(install_state.target(root, CONFIG_NAME))
        if (original is not None if fresh else original is None or original.text != text):
            raise ConfigError("engine.toml 在交互期间已被其他进程修改，请重新运行 init。")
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
            print("\n接入仓库命令", flush=True)
            with state.track(CONFIG_NAME):
                print("\n".join(detect.run(load_config(root), apply=True, probe_timeout=args.probe_timeout)))
        else:
            print("\n跳过探测和执行仓库命令。")
        if args.baseline:
            with state.track(BASELINE_NAME):
                print(scaffold.record_existing_baseline(root))
        config = load_config(root)
        diagnostics = doctor.diagnose(config)
        lines, _ = doctor.report(config, data=diagnostics)
        print("\n环境诊断\n" + "\n".join(lines), flush=True)
        if onboarding.signature_checks_enabled(config):
            print('如需豁免测试目录的签名注解检查，可在 Ruff 的 per-file-ignores 中为 "tests/**" 配置 ["ANN001", "ANN201"]。')
        with state.track(BASELINE_NAME):
            result = run_check(config, with_commands=run_commands)
    print("\n首次检查\n" + render(result))
    gates_ready = all(gate["status"] in {"active", "configured", "skipped"} for gate in diagnostics["gates"].values())
    if result.ok and diagnostics["status"] == "ok" and not diagnostics["tasks"] and gates_ready:
        print("接入完整。")
    return 0 if result.ok else 1


def _activate_clone(args: argparse.Namespace, root: Path, names: tuple[str, ...] | None, interactive: bool) -> int | None:
    if args.advanced or args.with_mypy or args.force or args.install_spec:
        return None
    if not (root / CONFIG_NAME).is_file() or not (root / ".git").exists():
        return None
    if (root / install_state.STATE).is_file() and doctor.commit_gate(root)["active"]:
        return None
    if interactive and input("检测到本仓已接入 vibe-engine，仅激活本地 Git / Agent 钩子并诊断环境？[Y/n] ").strip().lower() not in ("", "y", "yes"):
        return None
    config = load_config(root)
    lines = scaffold.activate_local(config, names)
    diagnostics, ok = doctor.report(config)
    print("\n".join([*lines, "", "环境诊断", *diagnostics]))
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
        print(f"依赖已就绪（{time.monotonic() - started:.2f} 秒）。")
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
        raise ConfigError(f"不认识的规则：{args.rule}。运行 `vibe-engine rules` 看现有规则。")
    events.record(root, {"kind": stats.FEEDBACK, "rule": args.rule, "false_positive": args.false_positive, "note": args.note})
    print(f"已记录对 {args.rule} 的反馈" + ("（误拦）。" if args.false_positive else "。"))
    return 0


def _positive_seconds(value: str) -> int:
    seconds = int(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("时限必须是正整数（秒）")
    return seconds


class _MainHelp(argparse.RawDescriptionHelpFormatter):
    def add_argument(self, action: argparse.Action) -> None:
        if action.dest != "command":
            super().add_argument(action)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vibe-engine", description="让每个仓都过同一套确定性检查",
        formatter_class=_MainHelp,
        epilog=(
            "日常使用\n  init, check, fix, verify, doctor\n\n"
            "规则与基线\n  rule, rules, baseline, guard, feedback\n\n"
            "报告与洞察\n  report, stats, graph, commands\n\n"
            "工作流与维护\n  git, deps, install-hooks, uninstall, ignore\n\n"
            "内部调用\n  hook\n\n"
            "运行 vibe-engine <命令> --help 查看用法。"
        ),
    )
    parser.add_argument("--version", action="version", version=__version__)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--root", help="仓库根目录（默认从当前目录向上找 engine.toml）")
    probe = argparse.ArgumentParser(add_help=False)
    probe.add_argument("--probe-timeout", type=_positive_seconds, default=detect.VALIDATE_TIMEOUT, metavar="SECONDS",
                       help=f"每条候选命令的试跑时限（默认 {detect.VALIDATE_TIMEOUT} 秒）")
    verbose = argparse.ArgumentParser(add_help=False)
    verbose.add_argument("--verbose", action="store_true", help="展开详细输出（agent 环境默认精简）")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    deps = migration.register(commands, shared)
    deps.add_parser("prepare", parents=[shared, verbose], help="准备本工作树的依赖环境").set_defaults(handler=_deps_prepare)

    check = commands.add_parser("check", parents=[shared, verbose], help="运行检查，只拦基线之外的新增违规")
    check.add_argument("--gate", choices=GATES, help="按关卡运行：hook 只跑快检查，ci 不改写基线")
    check.add_argument("--all", action="store_true", help="同时列出基线内的存量违规")
    check.add_argument("--format", choices=("text", "json"), default="text", help="输出格式：json 含全部违规、规则说明和代码上下文")
    check.add_argument("--context", type=int, default=export.DEFAULT_CONTEXT, help="json 里每条违规前后附几行代码，0 表示不附")
    check.add_argument("--trend", action="store_true", help="json 里附上 git 历史中基线的存量趋势")
    check.set_defaults(handler=_check)

    record = commands.add_parser("baseline", parents=[shared], help="把存量违规记入基线")
    scope = record.add_mutually_exclusive_group()
    scope.add_argument("--rule", action="append", default=[], help="只为这个规则前缀记录存量，可重复")
    scope.add_argument("--reset", action="store_true", help="整体重建基线")
    record.set_defaults(handler=_baseline)

    graph = commands.add_parser("graph", parents=[shared], help="将仓内导入图输出为 Mermaid")
    graph.add_argument("--depth", type=int, default=1, help="按路径的前几个分段聚合（默认 1）")
    graph.add_argument("--focus", help="只保留指定模块或路径及其直接上下游")
    graph.set_defaults(handler=_graph)

    guard = commands.add_parser("guard", parents=[shared], help="对比基准分支，拦截基线增长")
    guard.add_argument("--base", required=True, help="基准 git ref，例如 origin/main")
    guard.set_defaults(handler=_guard)

    workflow = commands.add_parser("git", help="同步基准、创建功能分支和交付")
    operations = workflow.add_subparsers(dest="operation", required=True)
    sync = operations.add_parser("sync", parents=[shared], help="获取远程基准并安全快进本地基准")
    sync.set_defaults(handler=_git_sync)
    start = operations.add_parser("start", parents=[shared, verbose], help="同步基准并创建功能工作树")
    start.add_argument("branch", help="功能分支名")
    start.add_argument("--path", type=Path, help="新工作树目录")
    start.set_defaults(handler=_git_start)
    finish = operations.add_parser("finish", parents=[shared, verbose], help="验证并交付当前分支")
    finish.add_argument("branch", nargs="?", help="从主目录交付指定的受管任务")
    finish.add_argument("--push", action="store_true", help="推送已验证的提交；PR 模式同时创建或复用 PR")
    finish.add_argument("--retarget", action="store_true", help="将尚无交付记录的任务改用当前 Git 工作流配置")
    finish.set_defaults(handler=_git_finish)
    cleanup = operations.add_parser("cleanup", parents=[shared], help="核对交付结果并清理受管工作树")
    cleanup.add_argument("branch", help="已交付的特性分支或已手动移除的任务")
    cleanup.set_defaults(handler=_git_cleanup)
    pre_push = operations.add_parser("pre-push", help="供 Git pre-push 钩子使用")
    pre_push.add_argument("remote")
    pre_push.add_argument("url")
    pre_push.set_defaults(handler=_git_pre_push)

    rule = commands.add_parser("rule", help="把一次纠正写成规则")
    kinds = rule.add_subparsers(dest="kind", required=True)
    ban = kinds.add_parser("ban", parents=[shared], help="禁用某个 API、命令、导入、调用或写法")
    ban.add_argument("api", nargs="?", help="Python 的点分名称，例如 time.sleep、pickle、print")
    ban.add_argument("--command", dest="command_name", help="Shell 的命令名，例如 eval（要配 --lang shell）")
    ban.add_argument("--pattern", help="ast-grep 模式，例如 'curl $$$A | sh'（要配 --name）")
    ban.add_argument("--name", help="--pattern 规则的名字，报错里显示为 banned:名字")
    ban.add_argument("--import", dest="module", help="JS/TS 的模块名，例如 react、lodash（要配 --lang js）")
    ban.add_argument("--names", action="append", help="只禁这个模块里的这些导出，可重复，例如 --names useEffect")
    ban.add_argument("--call", help="JS/TS 的函数调用，例如 setTimeout、console.log（要配 --lang js）")
    ban.add_argument("--why", required=True, help="为什么禁：这种写法造成什么问题")
    ban.add_argument("--instead", required=True, help="改用什么：正确做法和去哪里找")
    ban.add_argument("--lang", choices=KNOWN_LANGUAGES, default=DEFAULT_LANG, help="规则作用的语言")
    ban.add_argument("--bad", default="", help="应当被这条规则拦住的一段代码，用来证明规则能命中")
    ban.add_argument("--good", default="", help="不应被拦的一段代码，用来证明规则没有误伤")
    ban.add_argument("--shared", help="把规则写进这个共享文件（路径），并让本仓 extends 它，而不是写进本仓的 engine.toml")
    ban.add_argument("--path", action="append", default=[], help="只在这些路径下生效，可重复")
    ban.add_argument("--except", dest="except_paths", action="append", default=[], help="这些路径除外，可重复")
    ban.set_defaults(handler=_ban)
    boundary = kinds.add_parser("boundary", parents=[shared], help="禁止一个模块依赖另一些模块")
    boundary.add_argument("source", help="受约束的模块，例如 app.ui")
    boundary.add_argument("--forbid", action="append", required=True, help="不得导入的模块，可重复")
    boundary.add_argument("--why", required=True, help="为什么禁：这个依赖方向造成什么问题")
    boundary.add_argument("--instead", required=True, help="改用什么：应该通过哪一层访问")
    boundary.add_argument("--shared", help="把规则写进这个共享文件（路径），并让本仓 extends 它")
    boundary.add_argument("--bad", default="", help="应当被这条规则拦住的一段代码")
    boundary.add_argument("--good", default="", help="不应被拦的一段代码")
    boundary.add_argument("--lang", choices=KNOWN_LANGUAGES, default=DEFAULT_LANG, help="规则作用的语言")
    boundary.set_defaults(handler=_boundary)
    guide = kinds.add_parser("guide", parents=[shared], help="给已有规则（如 ruff 的某条）补充本仓的正确做法")
    guide.add_argument("rule", help="规则名或前缀，例如 ruff:BLE001、engine:comment-ban")
    guide.add_argument("--instead", required=True, help="本仓遇到这条报错时的正确做法")
    guide.set_defaults(handler=_guide)

    table = commands.add_parser("rules", parents=[shared], help="列出本仓的规则：由谁强制、存量、被拦次数、有没有证明能命中")
    table.add_argument("action", nargs="?", choices=("verify",), help="verify：用每条规则的 bad、good 示例检查它还能不能命中")
    table.add_argument("--format", choices=("text", "md", "json"), default="text")
    table.set_defaults(handler=_rules)

    init = commands.add_parser("init", parents=[shared, probe], help="在一个仓里接入配置和三个关卡，可重复运行")
    init.add_argument("--install-spec", help="覆盖 CI 的 pip 安装来源（默认从 PyPI 安装当前版本）")
    init.add_argument("--force", action="store_true", help="覆盖已有的 CI 工作流")
    init.add_argument("--advanced", action="store_true", help="打开完整接入选项，包括项目工作流、Agent 检查和安装范围")
    init.add_argument("--profile", choices=scaffold.PROFILES, default="balanced", help="规则的严格程度：minimal 只查会出错的；balanced（默认）再加禁止屏蔽；strict 再加禁止注释、docstring 只留公开接口、风格类规则")
    base = init.add_mutually_exclusive_group()
    base.add_argument("--baseline", action="store_true", default=True, help="接入后记录存量基线（默认，兼容旧用法）")
    base.add_argument("--no-baseline", dest="baseline", action="store_false", help="跳过接入时记录存量基线")
    init.add_argument("--no-commands", action="store_true", help="跳过探测和执行仓库命令")
    init.add_argument("--no-gitignore", action="store_true", help="Skip importing common .gitignore rules on first setup")
    init.add_argument("--yes", action="store_true", help="跳过交互，首次使用推荐值，重跑沿用已保存的选择")
    init.add_argument("--agents", help="覆盖本次接入的 Agent，逗号分隔：claude、codex（省略时使用已保存的选择或自动探测）")
    init.add_argument("--with-mypy", action="store_true", help="接入 Mypy 并记录已有类型违规，必要时用 uv 添加开发依赖")
    init.add_argument("--package", help="把 Mypy 添加到指定的 uv 工作区成员")
    init.add_argument("--dry-run", action="store_true", help="预览 --with-mypy 的变更")
    init.set_defaults(handler=_init)

    ignore = commands.add_parser("ignore", help="Suggest .gitignore rules for untracked files")
    ignore.add_argument("--root", help="Path inside the Git worktree (defaults to the current directory)")
    ignore.add_argument("--apply", action="store_true", help="Write the proposed rules without prompting")
    ignore.add_argument("--lang", choices=("en", "zh"), help="Override the repository's language preference")
    ignore.set_defaults(handler=_ignore)

    remove = commands.add_parser("uninstall", parents=[shared], help="预览移除当前项目的接入配置")
    remove.add_argument("--yes", action="store_true", help="执行卸载")
    remove.add_argument("--purge", action="store_true", help="同时清理规则配置、基线和功能地图")
    remove.set_defaults(handler=_uninstall)

    install = commands.add_parser("install-hooks", help="把 agent 钩子装到用户级配置，对所有仓生效（绝对路径，桌面应用也找得到）")
    install.add_argument("--agents", help="逗号分隔：claude、codex（默认两个都装）")
    install.add_argument("--dry-run", action="store_true", help="只显示会改什么，不写文件")
    install.set_defaults(handler=_install_hooks)

    page = commands.add_parser("report", parents=[shared], help="生成只读的静态网页，按规则和目录浏览违规、看修复指引")
    page.add_argument("--output", help=f"输出位置（默认 {webreport.DEFAULT_OUTPUT}，并自动排除出 git）")
    page.set_defaults(handler=_report)

    fix = commands.add_parser("fix", parents=[shared], help="自动修复可以安全修复的违规（ruff、shellcheck），改完重新检查")
    fix.add_argument("--rule", action="append", default=[], help="只修这个规则前缀，可重复，例如 ruff:F401")
    fix.add_argument("--path", action="append", default=[], help="只修这些路径下的文件，可重复")
    fix.add_argument("--dry-run", action="store_true", help="只显示会运行什么，不改文件")
    fix.set_defaults(handler=_fix)

    suggest = commands.add_parser(
        "commands", parents=[shared, probe], help="探测并运行项目命令，只有 --apply 才写入 engine.toml",
        description="即使没有 --apply，也会实际执行探测到的项目命令。请只在信任的仓库中运行。",
    )
    suggest.add_argument("--apply", action="store_true", help="把验证通过的命令写进 engine.toml")
    suggest.set_defaults(handler=_commands)

    prove = commands.add_parser("verify", parents=[shared, verbose], help="运行一条验证命令并记录结果，或查询当前待验证的命令")
    prove.add_argument("name", nargs="?", help="engine.toml 里 [[command]] 的 name")
    prove.add_argument("--needed", action="store_true", help="只查询缺少有效验证记录的关联命令，不执行命令")
    prove.add_argument("--path", action="append", help="--needed 时用指定文件代替 Git 改动列表，可重复（相对仓库根目录或绝对路径）")
    prove.add_argument("--add", action="store_true", help="新增一条验证命令：先实际运行一次，通过才写进 engine.toml")
    prove.add_argument("--run", help="--add 时要运行的命令")
    prove.add_argument("--files", nargs="+", action="extend", default=[], help="--add 时：改了这些文件（glob）就要重新验证")
    prove.add_argument("--feature", help="--add 时：功能地图里这个功能的叫法")
    prove.set_defaults(handler=_verify)

    note = commands.add_parser("feedback", parents=[shared], help="记录对一条规则的反馈，例如这次拦错了")
    note.add_argument("rule", help="规则名，例如 banned:time.sleep")
    note.add_argument("--false-positive", action="store_true", help="这次拦错了")
    note.add_argument("--note", default="", help="补充说明")
    note.set_defaults(handler=_feedback)

    health = commands.add_parser("doctor", parents=[shared], help="检查环境：各语言的文件数、需要的工具装了没有")
    health.set_defaults(handler=_doctor)

    hooks = commands.add_parser("hook", help="供 agent 的 hook 调用")
    hook_events = hooks.add_subparsers(dest="event", required=True)
    stop = hook_events.add_parser("stop", help="agent 结束前运行检查，未通过则拦截")
    stop.set_defaults(handler=_hook_stop)
    editing = hook_events.add_parser("edit", help="agent 改完一个文件后只检查这个文件，有新增违规就拦回去")
    editing.set_defaults(handler=_hook_edit)
    opening = hook_events.add_parser("session", help="agent 会话开始时输出本仓的规则摘要")
    opening.set_defaults(handler=_hook_session)
    submit = hook_events.add_parser("prompt", help="agent 收到用户消息时记下当时的改动，收工时只检查这一轮新改的文件")
    submit.set_defaults(handler=_hook_prompt)

    preparation = hook_events.add_parser("prepare", help="首次编辑前验证当前 Git 分支")
    preparation.set_defaults(handler=_hook_prepare)

    skill = hook_events.add_parser("skill", help="记录本仓 skill 的一次触发")
    skill.set_defaults(handler=_hook_skill)

    summary = commands.add_parser("stats", parents=[shared], help="统计钩子拦截、修复和输出开销")
    summary.add_argument("--json", action="store_true", help="输出 JSON")
    summary.add_argument("--attention", action="store_true", help="列出值得看一眼的规则：被放行过的、反复被拦的、从没拦过的、没有示例的")
    summary.add_argument("--by-agent", "--activity", action="store_true", help="显示钩子摩擦详情及各关卡和执行环境的活动；与 --attention 同用时按 Agent 拆分反复违规")
    summary.add_argument("--trial", action="store_true", help="对照两周试用的标准给出是否达标（误拦比例、连拦 3 次放行、同一会话内改好的比例）")
    summary.set_defaults(handler=_stats)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except ConfigError as error:
        print(f"vibe-engine：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
