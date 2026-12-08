from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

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
GIT_MODES = {"off": "关闭", "local": "本地合入", "pr": "GitHub PR（禁止直接推送基准分支）"}
PLAN_MODES = {"off": "关闭", "local": "仅本地保存", "tracked": "纳入 Git"}
RECEIPT_LABELS = {"changes": "有改动时", "always": "总是", "never": "从不"}
SHELL_OPTIONAL = "check-set-e-suppressed"
RUFF_GROUPS = (
    ("python-basics", "常见错误（未定义名称、可变默认参数、闭包变量）", DEFAULT_RUFF_SELECT),
    ("python-exceptions", "异常处理（空 except、捕获过宽）", ("E722", "S110", "S112", "BLE001")),
    ("python-debug", "遗留断点", ("T100",)),
    ("pytest-assertions", "pytest 断言检查", onboarding.PYTEST_RULES),
    ("python-annotations", "函数签名类型标注", onboarding.ANNOTATIONS),
    ("python-async", "async 中的阻塞调用和丢失的任务引用", ("ASYNC210", "ASYNC230", "ASYNC251", "RUF006")),
    ("python-request", "HTTP 请求缺少超时或关闭证书验证", ("S113", "S501")),
    ("python-risky", "危险调用（动态求值、不安全 YAML、使用 Shell 启动子进程）", ("S506", "S602", "S307")),
    ("python-modern", "简化代码与现代化写法", ("SIM", "UP")),
    ("python-complexity", "函数复杂度", ("C901",)),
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
            return Option(key, "常见错误（沿用仓内 Ruff 配置）", config.ruff_enabled, locked=True)
        label += "（加到仓内 Ruff 配置之上）"
    partial = config.ruff_enabled and not active and any(_covered(code, selectors) for code in codes)
    return Option(key, label + ("（部分已启用）" if partial else ""), active, recommended, active and inherited)


def _has_async(root: Path, files: list[str]) -> bool:
    for path in files:
        with (root / path).open(encoding="utf-8", errors="replace") as source:
            if any(re.match(r"\s*async\s+def\s+", line) for line in source):
                return True
    return False


def _modes(group: str, label: str, modes: dict[str, str], current: str) -> list[Option]:
    return [Option(f"{group}-{mode}", f"{label} · {name}", mode == current, group=group) for mode, name in modes.items()]


def pages(
    config: Config, candidates: dict[str, detect.Candidate], fresh: bool, explicit_mypy: bool,
    agent_override: tuple[str, ...] | None = None, plan_directory: str = DevelopmentPlans().directory,
    *, advanced: bool = False,
) -> list[tuple[str, list[Option]]]:
    found = discover(config)
    docstring_labels = {"allow": "允许", "public": "仅允许公开接口", "ban": "全部禁止"}
    docs_present = any(path.lower().endswith(".md") for path in all_files(config.root))
    docs_paths = ", ".join(config.docs.paths)
    result = [("通用约束", [
        Option("commit_msg", "校验 Git 提交标题（Conventional Commits）", config.init_commit_msg is True),
        Option("comment_ban", "禁止普通注释（comment_ban）", config.comment_ban),
        Option("no_suppression", "禁止就地屏蔽检查（no_suppression）", config.no_suppression),
        *(Option(f"docstrings-{mode}", f"Docstring · {docstring_labels[mode]}", config.docstrings == mode, group="docstrings")
          for mode in DOCSTRING_MODES),
        Option("cycles", "检查循环导入（Python 和 JS / TS）", config.import_cycles),
        Option("docs", "检查仓内 Markdown 链接" + ("（已检测到 Markdown）" if docs_present else ""), config.docs.enabled),
        Option("edit-docs", f"调整 Markdown 检查路径（{docs_paths}，启用后可改）", False),
    ])]
    pytest = "pytest" in candidates
    typed = explicit_mypy or config.mypy.enabled or (detect.has_mypy_config(config.root) and bool(mypy.version(config)))
    python = found.get("python", [])
    if python or ("python" in config.languages and (python_stubs(config) or pytest)):
        recommends = {
            "python-exceptions": True,
            "python-debug": True,
            "pytest-assertions": pytest,
            "python-annotations": typed or config.comment_ban and config.docstrings == "public",
            "python-async": fresh and _has_async(config.root, python),
        }
        options = [_ruff_option(config, key, label, codes, recommends.get(key, False)) for key, label, codes in RUFF_GROUPS]
        options += [
            Option("mypy", "Mypy 类型检查", config.mypy.enabled, typed, explicit_mypy or (not typed and not config.mypy.command)),
            Option("python-tests", "测试完整性（pytest 的 skip 和 xfail）", _preset_active(config, PYTHON_TEST), pytest),
            _command_option(config, candidates, "pytest", "纳入 pytest 测试命令"),
        ]
        result.append(("Python", options))
    if found.get("shell"):
        enabled = config.shellcheck_enabled
        level = SHELLCHECK_SEVERITIES.index(config.shellcheck_severity)
        result.append(("Shell", [
            Option("shell-basics", "ShellCheck 常见错误（当前级别 " + config.shellcheck_severity + "）", enabled),
            Option("shell-info", "检查未引用的变量等 info 级问题", enabled and level >= 2),
            Option("shell-style", "检查 style 级问题", enabled and level >= 3),
            Option("shell-errexit", "检查 set -e 被抑制的情况", enabled and SHELL_OPTIONAL in config.shellcheck_enable),
        ]))
    native = config.tsc.enabled or detect.native_tsc_available(config)
    if found.get("js") or "js" in config.languages and (native or any(name in candidates for name in ("test", "typecheck", "eslint"))):
        result.append(("JS / TS", _js_options(config, candidates, native, fresh)))
    if fresh and not advanced:
        core = [option for option in result[0][1] if option.key in {"no_suppression", "cycles", "docs"}]
        languages = result[1:]
        if len(languages) > 1:
            languages = [("语言规则", [
                replace(option, label=f"{title} · {option.label}") for title, options in languages for option in options
            ])]
        return [("通用约束", core), *languages]
    workflow = config.git_workflow
    plans = config.development_plans
    plan_mode = ("tracked" if plans.git_tracked else "local") if plans else "off"
    result.append(("项目工作流", [
        *_modes("git", "Git 交付", GIT_MODES, workflow.mode),
        Option("edit-git", f"调整 Git 远程和基准分支（{workflow.remote}/{workflow.base}，启用后可改）", False),
        *_modes("plans", "开发计划", PLAN_MODES, plan_mode),
        Option("edit-plans", f"调整开发计划目录（{plans.directory if plans else plan_directory}/，启用后可改）", False),
    ]))
    result.append(("Agent 检查", [
        *_modes("on-edit", "编辑后检查（仅 Claude Code）",
                {"off": "关闭", "hard": "仅硬规则（默认）", "all": "全部静态规则"}, config.hook_on_edit),
        Option("autofix", "收工前自动修复（会修改工作区文件）", config.hook_autofix),
        *_modes("receipt", "收工回执", {mode: RECEIPT_LABELS[mode] for mode in RECEIPT_MODES}, config.hook_receipt),
    ]))
    chosen_agents = agent_override if agent_override is not None else config.init_agents
    if chosen_agents is None:
        chosen_agents = agents.detect_agents(config.root)
    result.append(("安装范围", [
        *(Option(agent, f"接入 {label} 的项目钩子和 Skill", agent in chosen_agents, locked=agent_override is not None)
          for agent, label in ((agents.CLAUDE, "Claude Code"), (agents.CODEX, "Codex"))),
        Option("generate_ci", "缺少时生成 GitHub Actions 模板（可改为沿用已有 CI）", config.init_generate_ci),
    ]))
    return result


def _js_options(config: Config, candidates: dict[str, detect.Candidate], native: bool, fresh: bool) -> list[Option]:
    script = _command_option(config, candidates, "typecheck", "复用项目的 TypeScript 类型检查")
    options = [_command_option(config, candidates, "eslint", "复用项目的 ESLint")]
    if native:
        custom = detect.has_custom_typecheck(config, candidates.get("typecheck"))
        options.append(Option("tsc", "TypeScript 类型检查（按行记录存量）", config.tsc.enabled,
                              fresh and not custom, custom and not config.tsc.enabled))
        script = replace(script, recommended=script.recommended and not (config.tsc.enabled or (fresh and not custom)))
    return [
        *options, script,
        Option("js-tests", "测试完整性（only 和 skip）", _preset_active(config, JS_TEST), "test" in candidates),
        Option("js-debug", "遗留 debugger 和空 catch", _preset_active(config, PRESETS["js-debug"]), True),
        Option("js-any", "禁止 TypeScript 的 as any", _preset_active(config, PRESETS["js-any"])),
        _command_option(config, candidates, "test", "纳入项目测试脚本"),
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
    return Option(name, f"{label}（{candidate.run}）" if candidate else f"{label}（未检测到）", False, candidate is not None and name not in config.init_skip_commands, candidate is None)


def _option_lines(options: list[Option], cursor: int, selected: set[str]) -> list[tuple[str, str]]:
    lines = []
    for index, option in enumerate(options):
        focused = index == cursor
        checked = option.key in selected
        marker = ("(●)" if checked else "( )") if option.group else ("[x]" if checked else "[ ]")
        lock = " · 由项目配置管理或当前不可用" if option.locked else ""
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
        return f"仓库接入  {current + 1}/{len(choices)}  {choices[current][0]}"

    def options() -> FormattedText:
        return FormattedText(_option_lines(choices[current][1], cursors[current], selected))

    def help_text() -> str:
        action = "下一页" if current + 1 < len(choices) else "确认"
        back = " · Esc 返回" if current else ""
        return f"↑↓ 移动 · 空格 勾选 · Enter {action}{back} · Ctrl+C 取消"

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
    agent_override: tuple[str, ...] | None = None, advanced: bool = False,
) -> tuple[str, bool, list[str]]:
    if not (fresh or interactive):
        return text, True, onboarding.dependency_preview(config)
    plan_directory = tomllib.loads(text).get("development_plans", {}).get("directory", DevelopmentPlans().directory)
    choices = pages(config, candidates, fresh, explicit_mypy, agent_override, plan_directory, advanced=advanced)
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
    notes = [f"{'启用' if changes[option.key] else '关闭'} {title} · {option.label}"
             for title, options in choices for option in options
             if option.key in changes and not option.key.startswith("edit-") and (not option.group or changes[option.key])]
    updated = _apply(text, config, candidates, changes)
    if any(agent in changes for agent in agents.AGENTS):
        updated = init_toml.set_key(updated, "init", "agents", [agent for agent in agents.AGENTS if agent in selected])
    updated = _workflow_settings(updated, config, selected, changes, plan_directory)
    planned = parse_config(updated, config.root)
    updated = onboarding.register_dependency_roots(updated, planned)
    preview = onboarding.dependency_preview(planned)
    if interactive:
        print("\n".join(preview))
    else:
        notes.extend(preview)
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
        paths = _setting("Markdown 检查路径（逗号分隔）", ", ".join(config.docs.paths))
        text = init_toml.set_key(text, "docs", "paths", [path.strip() for path in paths.split(",")])
    for mode in GIT_MODES:
        if changes.get(f"git-{mode}"):
            text = init_toml.set_key(text, "git_workflow", "mode", mode)
    if "edit-git" in selected and "git-off" not in selected:
        for key, label, current in (("remote", "Git 远程", config.git_workflow.remote),
                                    ("base", "Git 基准分支", config.git_workflow.base)):
            text = init_toml.set_key(text, "git_workflow", key, _setting(label, current))
    for mode in PLAN_MODES:
        if changes.get(f"plans-{mode}"):
            text = init_toml.set_key(text, "development_plans", "enabled", mode != "off")
            if mode != "off":
                text = init_toml.set_key(text, "development_plans", "git_tracked", mode == "tracked")
    if "edit-plans" in selected and "plans-off" not in selected:
        text = init_toml.set_key(text, "development_plans", "directory", _setting("开发计划目录", plan_directory))
    return text


def record_loosening(text: str, before: Config) -> str:
    removed = list(dict.fromkeys(loosening.diff(before, parse_config(text, before.root))))
    if not removed:
        return text
    print("\n这次会放宽以下检查：", *(f"\n  {item}" for item in removed), sep="")
    why = input("请输入放宽原因（直接回车取消本次调整）： ").strip()
    if not why:
        raise ConfigError("已取消本次规则调整。")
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
            raise ConfigError("无法补记新规则的基线：" + "；".join([*previous.errors, *current.errors]))
        old = baseline.count(previous.violations)
        additions = baseline.count(current.violations) - old
        for key, amount in additions.items():
            stored[key] = min(stored[key], old[key]) + amount
    if init_toml.read_config_text(path) != original:
        raise ConfigError("engine.toml 在交互期间已被其他进程修改，请重新运行 init。")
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
    return [f"新规则基线：补记 {sum(additions.values())} 处存量违规。"]
