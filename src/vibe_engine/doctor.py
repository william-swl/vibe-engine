from __future__ import annotations

import re
import shlex
import sys

from . import __version__, agents, astgrep, baseline, codex_status, events, freeze, onboarding
from .checks import mypy
from .config import Config, shared_path
from .files import discover


def _line(ok: bool, text: str) -> str:
    return f"  {'正常' if ok else '缺失'}  {text}"


def hook_checks(config: Config) -> list[dict]:
    return [
        {"agent": agent, "event": event, "scope": scope, "present": agents.hook_state(path, event).present}
        for agent in agents.AGENTS
        for event in agents.HOOK_WORDS
        if agent == agents.CLAUDE or event in {"Stop", "SessionStart", "UserPromptSubmit"}
        for scope, path in (("project", config.root / agents.HOOK_FILES[agent]), ("user", agents.user_hook_file(agent)))
    ]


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


def health(config: Config, counts: dict[str, int], recorded: list[dict]) -> dict:
    stored = baseline.load(config.root)
    seen = {agent: max((str(row.get("at", "")) for row in recorded if row.get("agent") == agent and row.get("gate") in ("hook", "edit")), default="") for agent in agents.AGENTS}
    return {
        "codex": codex_status.inspect(config.root),
        "tools": tool_checks(config, counts),
        "hooks": hook_checks(config),
        "skills": skill_checks(config),
        "last_hook": seen,
        "baseline": {"present": stored is not None, "count": sum((stored or {}).values())},
        "tasks": [task.render() for task in _tasks(config, has_baseline=stored is not None, python_files=bool(counts.get("python")))],
        "warnings": [*missing_references(config), *feature_map_problems(config), *shared_warnings(config), *expired_freezes(config)],
    }


def agent_lines(config: Config) -> list[str]:
    lines = ["agent 钩子（agent 收工时自动检查）："]
    bare = False
    configured = False
    for agent in agents.AGENTS:
        project = agents.hook_state(config.root / agents.HOOK_FILES[agent])
        user = agents.hook_state(agents.user_hook_file(agent))
        configured = configured or project.present or user.present
        bare = bare or any(state.present and state.command == agents.BARE_COMMAND for state in (project, user))
        where = [name for name, state in (("项目", project), ("用户", user)) if state.present]
        lines.append(_line(bool(where), f"{agent}：" + ("、".join(where) + "级已接入" if where else "没有接入")))
        prompt = agents.hook_state(config.root / agents.HOOK_FILES[agent], "UserPromptSubmit").present or agents.hook_state(
            agents.user_hook_file(agent), "UserPromptSubmit"
        ).present
        if where and not prompt:
            lines.append(f"        {agent} 缺 UserPromptSubmit 钩子：收工检查分不清哪些改动是 agent 这一轮做的，会检查所有未提交的改动；重新运行 `vibe-engine init` 或 `install-hooks` 补上")
        opening = agents.hook_state(config.root / agents.HOOK_FILES[agent], "SessionStart").present or agents.hook_state(
            agents.user_hook_file(agent), "SessionStart"
        ).present
        if where and not opening:
            lines.append(f"        {agent} 缺 SessionStart 钩子：agent 开工时看不到本仓的规则摘要，收工被拦才知道；重新运行 `vibe-engine init` 或 `install-hooks` 补上")
        if project.present and user.present:
            lines.append(f"        {agent} 的项目级和用户级钩子都在，收工时会各运行一次，留一个就够")
    if not configured:
        lines.append("        没有任何钩子：agent 收工时不会自动检查，提交关卡和 CI 仍会拦。`vibe-engine init` 接入本仓，`vibe-engine install-hooks` 接入所有仓")
    if bare and not agents.bare_command_findable():
        lines.append("        钩子用的是裸命令 vibe-engine，图形界面启动的应用 PATH 里可能没有它；运行 `vibe-engine install-hooks` 改用绝对路径")
    return lines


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
        for reference in PATH_REFERENCE.findall(text):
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


def stale_skills(config: Config) -> list[str]:
    return [
        f"{item['path']} 和当前版本的模板不一致：重新运行 `vibe-engine init` 更新（手改的内容会被覆盖）"
        for item in skill_checks(config) if item["status"] == "stale"
    ]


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
        found.append({"name": name, "status": status, "detail": detail, "version": version or ""})
    if config.mypy.enabled:
        version = mypy.version(config)
        invocation = shlex.join(mypy.command(config))
        detail = f"Mypy {version}（{invocation}）" if version else f"Mypy 缺失或无法运行（{invocation}）。请在项目环境安装 Mypy，或设置 [mypy].command。"
        found.append({"name": "mypy", "status": "ready" if version else "missing", "detail": detail, "version": version or ""})
    return found


def report(config: Config) -> tuple[list[str], bool]:
    discovered = discover(config)
    counts = {name: len(files) for name, files in discovered.items()}
    lines = [
        f"vibe-engine {__version__}，Python {sys.version_info.major}.{sys.version_info.minor}",
        f"仓库：{config.root}",
        "语言和文件数：" + "，".join(f"{name} {counts[name]}" for name in config.languages),
    ]
    tools = tool_checks(config, counts)
    lines.append("工具：")
    lines += [_line(item["status"] != "missing", item["detail"]) for item in tools]
    ok = all(item["status"] != "missing" for item in tools)
    lines += agent_lines(config)
    codex = codex_status.inspect(config.root)
    if codex["hooks"]:
        flag = {True: "启用", False: "停用", None: "无法确认"}.get(codex["enabled"], "无法确认")
        labels = {"trusted": "已信任", "untrusted": "未信任", "unknown": "无法确认", "unreviewed": "未审查", "disabled": "已停用", "mismatch": "定义不匹配或版本不兼容"}
        lines.append(f"  Codex 钩子功能：{flag}；项目信任：{labels[codex['project']]}")
        lines += [f"    {row['scope']} / {row['event']}：{labels[row['status']]}" for row in codex["hooks"]]
        if task := codex_status.todo(codex):
            lines.append("    " + task)
    if agents.hook_state(config.root / agents.HOOK_FILES[agents.CODEX]).present and not any(
        row.get("agent") == agents.CODEX and row.get("gate") == "hook" for row in events.load(config.root)
    ):
        lines.append("  本机保留的事件中没有 Codex 收工钩子的运行记录。")
    for warning in [*missing_references(config), *feature_map_problems(config), *shared_warnings(config), *expired_freezes(config), *stale_skills(config)]:
        lines.append(_line(False, warning))
    stored = baseline.load(config.root)
    if stored is None:
        lines.append("基线：还没有，运行 `vibe-engine baseline` 记录存量")
    else:
        lines.append(f"基线：{sum(stored.values())} 处存量违规")
    tasks = _tasks(config, has_baseline=stored is not None, python_files=bool(counts.get("python")))
    if tasks:
        lines += ["还需要你做：", *(f"  - {task.render()}" for task in tasks)]
    lines.append("环境完整。" if ok else "环境不完整：上面标“缺失”的工具会让检查直接失败。")
    return lines, ok
