from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path

from . import __version__, agents, astgrep, baseline, codex_status, events, freeze, onboarding
from .checks import mypy
from .config import BASELINE_NAME, Config, shared_path
from .files import discover, git


def _line(ok: bool, text: str) -> str:
    return f"  {'正常' if ok else '缺失'}  {text}"


def hook_checks(config: Config) -> list[dict]:
    rows = []
    for agent in agents.AGENTS:
        for scope, path in (("project", config.root / agents.HOOK_FILES[agent]), ("user", agents.user_hook_file(agent))):
            for event in agents.HOOK_WORDS:
                supported = agent == agents.CLAUDE or event in {"Stop", "SessionStart", "UserPromptSubmit"}
                state = agents.hook_state(path, event) if supported else agents.HookState(False)
                rows.append({"agent": agent, "scope": scope, "event": event, "supported": supported,
                             "present": state.present, "bare": state.command == agents.BARE_COMMAND})
    return rows


def skill_checks(config: Config) -> list[dict]:
    from .scaffold import TEMPLATES, template_skill

    found = []
    for agent in agents.AGENTS:
        for name in agents.SKILL_NAMES:
            relative = agents.skill_path(agent, name)
            copy = config.root / relative
            if not copy.is_file():
                status = "missing"
            else:
                status = "ready" if copy.read_bytes() == (TEMPLATES / template_skill(name)).read_bytes() else "stale"
            found.append({"agent": agent, "skill": name, "path": relative, "status": status})
    return found


def _tasks(config: Config, *, has_baseline: bool, python_files: bool) -> list[onboarding.Task]:
    from . import detect

    return [
        task for task in onboarding.tasks(config, has_baseline=has_baseline, python_files=python_files)
        if task.command != "vibe-engine commands" or any(
            item.name != "mypy" and detect.configured_command(config, item) is None
            for item in detect.candidates(config.root)
        )
    ]


def _item(level: str, title: str, detail: str = "", command: str = "") -> dict[str, str]:
    return {"level": level, "title": title, "detail": detail, "command": command}


_PRE_PUSH_ENTRY = re.compile(
    r'(exec[ \t]+)?(?:(?:[\w./-]*/)?vibe-engine|sh[ \t]+scripts/vibe-engine\.sh)[ \t]+git[ \t]+pre-push'
    r'[ \t]+(?:--[ \t]+)?(?:"\$@"|"\$\{@\}"|"\$1"[ \t]+"\$2")'
    r'([ \t]*\|\|[ \t]*exit[ \t]+"?\$\?"?)?(?:[ \t]+#.*)?'
)
_SHELL_SHEBANG = re.compile(r"#![ \t]*\S*/(?:env[ \t]+)?(?:sh|bash|dash|ksh|zsh)")


def _shell_body(text: str) -> list[str]:
    return [line for raw in text.splitlines() if (line := raw.strip()) and not line.startswith("#")]


def _direct_pre_push(text: str) -> bool:
    if text.startswith("#!") and not _SHELL_SHEBANG.fullmatch(text.splitlines()[0].strip()):
        return False
    body = _shell_body(text)
    for index, line in enumerate(body):
        if re.fullmatch(r"set[ \t]+-[eu]+(?:[ \t]+#.*)?", line):
            continue
        entry = _PRE_PUSH_ENTRY.fullmatch(line)
        return entry is not None and (index == len(body) - 1 or bool(entry[1] or entry[2]))
    return False


def _hook_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def commit_gate(root: Path) -> dict:
    from .scaffold import _active_hooks

    def result(status: str, detail: str, *, configured: bool = False, command: str = "") -> dict:
        return {"status": status, "detail": detail, "configured": configured, "active": status == "active", "command": command}

    top = git(root, "rev-parse", "--show-toplevel")
    if top.returncode:
        return result("unknown", "无法定位 Git 工作树。")
    git_root = Path(top.stdout.strip())
    try:
        located = _active_hooks(git_root)
        if located is None:
            return result("unknown", "无法定位 Git 生效的钩子目录。")
        folder, names = located
        target = folder / "pre-commit"
        text = _hook_text(target)
        shared = git_root / ".githooks" / "pre-commit"
        framework = git_root / ".pre-commit-config.yaml"
        framework_entry = onboarding.framework_commit(framework)
        direct_entry = onboarding.direct_commit(text)
        framework_hook = "pre_commit" in text and "hook-impl" in text and "--config=.pre-commit-config.yaml" in text
        if "pre-commit" in names and (direct_entry or (framework_hook and framework_entry)):
            return result("active", f"生效的 Git 钩子已接入 · {target}", configured=True)
        shared_entry = onboarding.direct_commit(_hook_text(shared))
        configured = direct_entry or shared_entry or framework_entry
        if target.is_file():
            return result("inactive", f"检查 {target} 的执行权限和提交检查命令。", configured=configured)
        if framework.is_file():
            return result("inactive", "检查 pre-commit 配置是否接入 vibe-engine，并确认已安装 Git 钩子。", configured=configured)
        hooks_path = git(git_root, "config", "--get", "core.hooksPath")
        if shared_entry and os.access(shared, os.X_OK) and not names and hooks_path.returncode == 1:
            return result("inactive", "仓库提供了 .githooks/pre-commit，当前克隆尚未启用。", configured=True,
                          command="git config core.hooksPath .githooks")
        return result("inactive", f"在当前 Git 钩子目录 {folder} 接入 vibe-engine 提交检查。", configured=configured)
    except OSError:
        return result("unknown", "无法读取 Git 钩子或其配置。")


def _framework_message_hook(text: str) -> bool:
    body = _shell_body(text)
    options = "\n".join(body)
    return (
        "hook-impl" in options and "--config=.pre-commit-config.yaml" in options
        and re.search(r"--hook-type(?:=|[ \t]+)commit-msg\b", options) is not None
        and any(re.match(r'(?:exec[ \t]+)?(?:[^ \t]*/)?(?:python[\d.]*|"\$INSTALL_PYTHON")[ \t]+-m[ \t]*pre_commit[ \t]+', line)
                for line in body)
    )


def _commit_message_gate(root: Path) -> dict[str, str]:
    from .scaffold import _active_hooks, _template

    try:
        active = _active_hooks(root)
        if active is None:
            return {"status": "unknown", "detail": "无法定位 Git 生效的 commit-msg 钩子。"}
        folder, names = active
        target = folder / "commit-msg"
        if "commit-msg" not in names:
            detail = f"请检查 {target} 的执行权限。" if target.is_file() else f"未发现 {target}，可运行 init 或手动接入。"
            return {"status": "inactive", "detail": detail}
        text = _hook_text(target)
        template = _template("commit-msg")
        if text == template:
            return {"status": "active", "detail": f"生效的 Git 钩子已接入 · {target}"}
        if _framework_message_hook(text):
            shared = root / ".githooks" / "commit-msg"
            framework = root / ".pre-commit-config.yaml"
            if onboarding.framework_commit_message(framework) and os.access(shared, os.X_OK) and _hook_text(shared) == template:
                return {"status": "active", "detail": f"pre-commit 框架已接入提交标题校验 · {target}"}
            return {"status": "inactive", "detail": "请核对 .pre-commit-config.yaml 的 commit-msg 条目及 .githooks/commit-msg 的执行权限。"}
        return {"status": "unknown", "detail": f"请核对现有 {target} 是否执行提交标题校验。"}
    except OSError:
        return {"status": "unknown", "detail": "无法读取 Git 的 commit-msg 钩子或其配置。"}


def _agent_notes(hooks: list[dict]) -> list[dict[str, str]]:
    found = []
    for agent in agents.AGENTS:
        for row in hooks:
            if row["agent"] == agent and row["event"] == "Stop" and row["present"] is None:
                scope = "用户" if row["scope"] == "user" else "项目"
                found.append(_item("warning", f"无法确认 {agent} 的{scope}级钩子", "请检查钩子文件的读取权限和 JSON 格式。"))
        present = [row for row in hooks if row["agent"] == agent and row["present"]]
        stops = [row for row in present if row["event"] == "Stop"]
        if not stops:
            continue
        configured = {row["event"] for row in present}
        if "UserPromptSubmit" not in configured:
            found.append(_item("warning", f"{agent} 缺 UserPromptSubmit 钩子", "收工检查会检查所有未提交的改动，可重新运行 init 或 install-hooks 补上。"))
        if "SessionStart" not in configured:
            found.append(_item("warning", f"{agent} 缺 SessionStart 钩子", "开工时无法看到规则摘要，可重新运行 init 或 install-hooks 补上。"))
        if len(stops) > 1:
            found.append(_item("warning", f"{agent} 的项目级和用户级钩子都在，收工时会各运行一次，留一个就够"))
    if all(row["present"] is False for row in hooks if row["event"] == "Stop"):
        found.append(_item("warning", "没有任何钩子", "Agent 收工时不会自动检查，可用 init 接入本仓，或用 install-hooks 接入所有仓。"))
    if any(row["bare"] for row in hooks) and not agents.bare_command_findable():
        found.append(_item("warning", "钩子通过 PATH 查找 `vibe-engine`，桌面应用可能找不到它。若钩子实际运行正常，无需处理。",
                           "若报找不到命令，可让应用的 PATH 包含安装目录，或改用用户级钩子。`vibe-engine install-hooks` 会安装使用绝对路径的用户级钩子，不会改写项目级钩子；同一 Agent 请只启用一套。"))
    return found


def _redact_home(value: str) -> str:
    return value.replace(str(Path.home()) + "/", "~/")


def _pre_push_active(root: Path) -> bool:
    from .scaffold import _active_hooks

    try:
        active = _active_hooks(root)
        return active is not None and "pre-push" in active[1] and _direct_pre_push(_hook_text(active[0] / "pre-push"))
    except OSError:
        return False


def _workflow_status(config: Config) -> dict:
    policy = config.git_workflow
    prepare = any(agents.hook_entries(path, "PreToolUse", "hook prepare", agents.PREPARE_MATCHER) for path in (
        config.root / agents.HOOK_FILES[agents.CLAUDE], agents.user_hook_file(agents.CLAUDE),
    ))
    push = policy.mode != "off" and _pre_push_active(config.root)
    return {"mode": policy.mode, "remote": policy.remote, "base": policy.base,
            "claude_edit": prepare, "codex_edit": False, "pre_push": push}


def _mypy_version_notes(root: Path, tools: list[dict[str, str]], has_baseline: bool) -> list[str]:
    current_mypy = next((tool["version"] for tool in tools if tool["name"] == "mypy"), "")
    if not current_mypy or not has_baseline:
        return []
    try:
        recorded_mypy = baseline.recorded_tools((root / BASELINE_NAME).read_text(encoding="utf-8")).get("mypy")
    except (OSError, UnicodeError):
        return []
    if isinstance(recorded_mypy, str) and recorded_mypy and recorded_mypy != current_mypy:
        note = (
            f"Mypy 版本已变化：基线记录为 {recorded_mypy}，当前为 {current_mypy}。"
            "请核对诊断变化，确认是存量后运行 `vibe-engine baseline --rule mypy:`。"
        )
        return [note]
    return []


def diagnose(config: Config, *, counts: dict[str, int] | None = None, recorded: list[dict] | None = None) -> dict:
    if counts is None:
        counts = {name: len(paths) for name, paths in discover(config).items()}
    if recorded is None:
        recorded = events.load(config.root)
    stored = baseline.load(config.root)
    hooks = hook_checks(config)
    expected = config.init_agents
    active_hooks = [row for row in hooks if expected is None or row["agent"] in expected]
    agent_notes = _agent_notes(active_hooks) if expected != () else []
    seen = {agent: max((str(row.get("at", "")) for row in recorded if row.get("agent") == agent and row.get("gate", "hook") == "hook"), default="") for agent in agents.AGENTS}
    codex = codex_status.inspect(config.root)
    codex_notes = []
    if (expected is None or agents.CODEX in expected) and (task := codex_status.todo(codex)):
        codex_notes.append(_item("warning", task))
    if any(row["agent"] == agents.CODEX and row["event"] == "Stop" and row["present"] for row in active_hooks) and not seen[agents.CODEX]:
        codex_notes.append(_item("warning", "本机保留的事件中没有 Codex 收工钩子的运行记录。"))
    skills = skill_checks(config)
    warnings = [*missing_references(config), *feature_map_problems(config), *shared_warnings(config), *expired_freezes(config), *_stale_skill_notes(skills)]
    tasks = _tasks(config, has_baseline=stored is not None, python_files=bool(counts.get("python")))
    tools = tool_checks(config, counts)
    warnings.extend(_mypy_version_notes(config.root, tools, stored is not None))
    warnings.extend(onboarding.ci_branch_warnings(config))
    missing = [item for item in tools if item["status"] == "missing"]
    commit = commit_gate(config.root)
    commit_msg = _commit_message_gate(config.root) if config.init_commit_msg is True else None
    workflow = _workflow_status(config)
    ci = onboarding.ci_gate(config)
    has_stop = any(row["event"] == "Stop" and row["present"] for row in active_hooks)
    unknown_stop = any(row["event"] == "Stop" and row["present"] is None for row in active_hooks)
    hook_status = "skipped" if expected == () else "configured" if has_stop else "unknown" if unknown_stop else "missing"
    items = [*(_item("serious", f"缺失必需工具 · {tool['name']}", tool["detail"]) for tool in missing)]
    if commit["status"] != "active":
        items.append(_item("serious" if commit["status"] == "inactive" else "warning", "本地提交关卡", commit["detail"], commit["command"]))
    if commit_msg and commit_msg["status"] != "active":
        items.append(_item("warning", "提交标题校验", commit_msg["detail"]))
    if ci["status"] == "unknown":
        items.append(_item("warning", "CI 接入待确认", ci["detail"]))
    if workflow["mode"] != "off" and not workflow["pre_push"]:
        items.append(_item("warning", "Git 推送关卡未确认", "运行 init 或将检查接入当前使用的 pre-push。"))
    items.extend([*agent_notes, *codex_notes, *(_item("warning", warning) for warning in warnings)])
    items.extend(_item("info" if "（可选）" in task.text else "warning", task.text, command=task.command) for task in tasks)
    return {
        "status": "broken" if missing or commit["status"] == "inactive" else "attention" if any(item["level"] != "info" for item in items) else "ok",
        "engine": {"version": __version__, "python": f"{sys.version_info.major}.{sys.version_info.minor}"},
        "languages": {name: counts.get(name, 0) for name in config.languages},
        "codex": codex, "codex_notes": codex_notes, "agent_notes": agent_notes,
        "tools": tools, "hooks": hooks, "skills": skills, "last_hook": seen,
        "gates": {
            "hook": {"status": hook_status, "detail": "按 Agent 显示配置及本机运行记录。"},
            "commit": {key: _redact_home(value) if key == "detail" else value for key, value in commit.items()},
            **({"commit_msg": {**commit_msg, "detail": _redact_home(commit_msg["detail"])}} if commit_msg else {}),
            "ci": ci,
        },
        "git_workflow": workflow,
        "baseline": {"present": stored is not None, "count": sum((stored or {}).values())},
        "tasks": [task.render() for task in tasks], "warnings": warnings,
        "items": [{key: _redact_home(value) if key == "detail" else value for key, value in item.items()} for item in items],
    }


def health(config: Config, counts: dict[str, int], recorded: list[dict]) -> dict:
    return diagnose(config, counts=counts, recorded=recorded)


def _agent_lines(hooks: list[dict], notes: list[dict[str, str]]) -> list[str]:
    lines = ["🪝 Agent 钩子 · 收工时自动检查"]
    for agent in agents.AGENTS:
        stops = [row for row in hooks if row["agent"] == agent and row["event"] == "Stop"]
        scopes = {row["scope"] for row in stops if row["present"]}
        where = [label for scope, label in (("project", "项目"), ("user", "用户")) if scope in scopes]
        if not where and any(row["present"] is None for row in stops):
            lines.append(f"  未知  {agent}：无法确认是否接入")
        else:
            lines.append(_line(bool(where), f"{agent}：" + ("、".join(where) + "级已接入" if where else "没有接入")))
    return [*lines, *("        " + _item_text(item) for item in notes)]


def agent_lines(config: Config) -> list[str]:
    hooks = hook_checks(config)
    return _agent_lines(hooks, _agent_notes(hooks))


def _item_text(item: dict[str, str]) -> str:
    return " · ".join(value for value in (item["title"], item["detail"], item["command"]) if value)


_WEB_URL = re.compile(r"https?://[^\s<>`]+", re.IGNORECASE)
PATH_REFERENCE = re.compile(r"[\w.@-]+(?:/[\w.@-]+)+\.(?:py|ts|tsx|js|jsx|mjs|sh|md|toml|json|yml|yaml)\b")


def expired_freezes(config: Config) -> list[str]:
    now = freeze.today()
    return [f"冻结已到期，可以删除：{', '.join(item.paths)}（{item.until}）" for item in config.frozen if not item.active(now)]


def missing_references(config: Config) -> list[str]:
    advice = [(f"banned:{item.api}", item.instead) for item in config.banned]
    advice += [(f"boundary:{item.source}", item.instead) for item in config.boundaries]
    advice += [(item.rule, item.instead) for item in config.guidance]
    found = []
    for rule, text in advice:
        for reference in PATH_REFERENCE.findall(_WEB_URL.sub(" ", text)):
            if not (config.root / reference).exists():
                found.append(f"{rule} 的“改用”写了 {reference}，仓里没有这个文件")
    return found


FEATURE_MAP = "docs/feature-map.md"
MAP_COMMAND = re.compile(r"验证命令[:：]\s*`([^`]+)`")
MAP_ENTRY = re.compile(r"入口[:：]\s*`([^`]+)`")
FILE_LIKE = re.compile(r"^[\w./@-]+\.\w+$")


def feature_map_problems(config: Config) -> list[str]:
    verified = [command for command in config.commands if command.verify]
    path = config.root / FEATURE_MAP
    if not path.is_file():
        return [f"有 {len(verified)} 条验证命令，但没有 {FEATURE_MAP}：运行 `vibe-engine init` 生成模板"] if verified else []
    text = re.sub(r"^## 示例.*?(?=^## |\Z)", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE | re.DOTALL)
    named = set(MAP_COMMAND.findall(text))
    known = {command.name for command in config.commands}
    found = [f"{FEATURE_MAP} 写的验证命令 {name} 在 engine.toml 里不存在" for name in sorted(named - known)]
    found += [f"验证命令 {command.name} 没有出现在 {FEATURE_MAP} 里：每个功能要写一节，并写上“验证命令：`{command.name}`”" for command in verified if command.name not in named]
    for entry in MAP_ENTRY.findall(text):
        if FILE_LIKE.match(entry) and not (config.root / entry).exists():
            found.append(f"{FEATURE_MAP} 写的入口文件 {entry} 不存在")
    return found


def _stale_skill_notes(skills: list[dict]) -> list[str]:
    return [
        f"{item['path']} 和当前版本的模板不一致：重新运行 `vibe-engine init` 更新（手改的内容会被覆盖）"
        for item in skills if item["status"] == "stale"
    ]


def stale_skills(config: Config) -> list[str]:
    return _stale_skill_notes(skill_checks(config))


def shared_warnings(config: Config) -> list[str]:
    found = []
    for ref in config.extends:
        if ref.startswith("preset:"):
            continue
        path = shared_path(ref, config.root)
        try:
            path.resolve().relative_to(config.root.resolve())
        except ValueError:
            found.append(f"共享规则 {ref} 在仓库之外：CI 和别的贡献者的机器上看不到它，CI 会因找不到文件而失败；放进仓库或改用内置清单")
    return found


def tool_checks(config: Config, counts: dict[str, int]) -> list[dict[str, str]]:
    uses_pattern = any(item.form == "pattern" for item in config.banned_for("python"))
    needs = {
        "ruff": bool(counts.get("python")) and config.ruff_enabled,
        "ast-grep": bool(counts.get("shell") or counts.get("js") or (counts.get("python") and uses_pattern)),
        "shellcheck": bool(counts.get("shell")) and config.shellcheck_enabled,
    }
    checks = (
        ("ruff", "ruff", astgrep.distribution_version("ruff"), None),
        ("ast-grep", "ast-grep-cli", astgrep.distribution_version("ast-grep-cli"), astgrep.find_tool("ast-grep")),
        ("shellcheck", "shellcheck-py", astgrep.distribution_version("shellcheck-py"), astgrep.find_tool("shellcheck")),
    )
    found = []
    for name, package, version, location in checks:
        installed = bool(version or location)
        detail = f"{name} {version or ''}".strip() + (f"（{location}）" if location else "")
        if not installed:
            detail = f"{name}：{'需要' if needs[name] else '没有文件需要'}，安装方式 `pip install {package}`"
        status = "ready" if installed else ("missing" if needs[name] else "unused")
        found.append({"name": name, "status": status, "detail": _redact_home(detail), "version": version or "", "where": _redact_home(str(location)) if location else ""})
    if config.mypy.enabled:
        version = mypy.version(config)
        invocation = shlex.join(mypy.command(config))
        detail = f"Mypy {version}（{invocation}）" if version else f"Mypy 缺失或无法运行（{invocation}）。请在项目环境安装 Mypy，或设置 [mypy].command。"
        found.append({"name": "mypy", "status": "ready" if version else "missing", "detail": _redact_home(detail), "version": version or "", "where": _redact_home(invocation)})
    return found


def _tool_lines(tools: list[dict[str, str]]) -> list[str]:
    status = {"ready": "正常", "missing": "缺失", "unused": "无需"}
    lines = ["🛠 工具", "  工具        状态  版本 / 路径或说明"]
    for item in tools:
        name = "Mypy" if item["name"] == "mypy" else item["name"]
        detail = item["detail"].removeprefix(name).lstrip(" ：")
        lines.append(f"  {name:<12}{status[item['status']]}  {detail or '—'}")
    return lines


def _codex_lines(codex: dict, notes: list[dict[str, str]]) -> list[str]:
    lines = []
    if codex["hooks"]:
        flag = {True: "启用", False: "停用", None: "无法确认"}.get(codex["enabled"], "无法确认")
        labels = {"trusted": "已信任", "untrusted": "未信任", "unknown": "无法确认", "unreviewed": "未审查", "disabled": "已停用", "mismatch": "定义不匹配或版本不兼容"}
        lines += [
            f"  钩子功能：{flag}；项目信任：{labels[codex['project']]}",
            "  范围      事件              审查状态",
        ]
        for row in codex["hooks"]:
            scope = {"project": "项目", "user": "用户"}.get(row["scope"], "未知")
            lines.append(f"  {scope}      {row['event']:<18}{labels[row['status']]}")
    lines.extend(f"  - {_item_text(item)}" for item in notes)
    return ["Codex 钩子审查", *lines] if lines else []


def report(config: Config, *, data: dict | None = None) -> tuple[list[str], bool]:
    if data is None:
        data = diagnose(config)
    ok = data["status"] != "broken"
    missing = any(tool["status"] == "missing" for tool in data["tools"])
    summary = "❌ 工具环境不完整：缺失的必需工具会导致检查失败" if missing else "✅ 工具环境完整"
    stored = data["baseline"]
    baseline_text = f"{stored['count']} 处存量违规" if stored["present"] else "还没有，运行 `vibe-engine baseline` 记录存量"
    engine = data["engine"]
    lines = [
        f"vibe-engine {engine['version']} · Python {engine['python']}",
        f"仓库：{config.root}",
        "语言和文件数：" + "，".join(f"{name} {count}" for name, count in data["languages"].items()),
        summary,
        "", *_tool_lines(data["tools"]),
        "", *_agent_lines(data["hooks"], data["agent_notes"]),
    ]
    if codex := _codex_lines(data["codex"], data["codex_notes"]):
        lines += ["", *codex]
    lines += ["", f"📦 基线：{baseline_text}", "", "三道关卡"]
    statuses = {"active": "已接入", "inactive": "需要处理", "configured": "已配置", "missing": "未配置",
                "unknown": "无法确认", "skipped": "已跳过"}
    for key, label in (("hook", "Agent 收工"), ("commit", "本地提交"), ("ci", "CI")):
        gate = data["gates"][key]
        lines.append(f"  {label} · {statuses[gate['status']]} · {gate['detail']}")
    if commit_msg := data["gates"].get("commit_msg"):
        lines.append(f"  提交标题校验 · {statuses[commit_msg['status']]} · {commit_msg['detail']}")
    workflow = data["git_workflow"]
    if workflow["mode"] != "off":
        edit = "已配置" if workflow["claude_edit"] else "未配置"
        push = "已接入" if workflow["pre_push"] else "未确认"
        lines.append(f"Git 工作流 · {workflow['mode']} · {workflow['remote']}/{workflow['base']} · Claude 写入前 {edit} · pre-push {push}")
        lines.append("  编辑前检查覆盖 Claude 文件编辑工具。Codex、外部终端与其他写入工具以推送关卡兜底。")
    if data["warnings"]:
        lines += ["", "⚠️ 配置提醒", *(f"  - {warning}" for warning in data["warnings"])]
    if data["tasks"] or data["gates"]["commit"]["command"]:
        lines += ["", "下一步", *(f"  - {task}" for task in data["tasks"])]
        if command := data["gates"]["commit"]["command"]:
            lines.append(f"  - 启用本地提交关卡：{command}")
    return lines, ok
