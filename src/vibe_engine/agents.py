from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from .files import write_atomic

CLAUDE = "claude"
CODEX = "codex"
AGENTS = (CLAUDE, CODEX)
BARE_COMMAND = "vibe-engine hook stop"
BARE_PROMPT_COMMAND = "vibe-engine hook prompt"
BARE_SESSION_COMMAND = "vibe-engine hook session"
BARE_EDIT_COMMAND = "vibe-engine hook edit"
EDIT_MATCHER = "Write|Edit|MultiEdit"
PREPARE_MATCHER = "Write|Edit|MultiEdit|NotebookEdit"
PREPARE_COMMAND = "vibe-engine hook prepare"
EDIT_AGENTS = (CLAUDE,)
HOOK_WORDS = {
    "Stop": "hook stop",
    "UserPromptSubmit": "hook prompt",
    "SessionStart": "hook session",
    "PostToolUse": "hook edit",
    "PreToolUse": "hook skill",
    "UserPromptExpansion": "hook skill",
}
PROMPT_TIMEOUT = 30
PREPARE_TIMEOUT = 45
TIMEOUT = 120
STATUS = "vibe-engine 检查"
MINIMAL_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
SKILL_DIRS = {CLAUDE: ".claude/skills", CODEX: ".agents/skills"}
CORE_SKILLS = ("correction-to-rule", "verify-feature")
MIGRATION_SKILL = "package-manager-migration"
SKILL_NAMES = (*CORE_SKILLS, MIGRATION_SKILL)


def skill_path(agent: str, name: str) -> str:
    return f"{SKILL_DIRS[agent]}/{name}/SKILL.md"

HOOK_FILES = {CLAUDE: ".claude/settings.json", CODEX: ".codex/hooks.json"}
TRUST_NOTE = "Codex 只在受信任的项目里读 .codex/hooks.json，并且要先审查钩子：CLI 里运行 /hooks，桌面应用在 设置 > 钩子。"


@dataclass(frozen=True)
class HookState:
    present: bool | None
    command: str = ""


def parse_agents(value: str | None) -> tuple[str, ...] | None:
    if not value:
        return None
    names = tuple(part.strip() for part in value.split(",") if part.strip())
    unknown = sorted(set(names) - set(AGENTS))
    if unknown or not names:
        raise ValueError(f"--agents 只能取 {', '.join(AGENTS)}，收到：{value}")
    return tuple(dict.fromkeys(names))


def detect_agents(root: Path) -> tuple[str, ...]:
    found = []
    if (root / ".claude").exists() or (root / "CLAUDE.md").exists():
        found.append(CLAUDE)
    if (root / ".codex").exists() or (root / ".agents").exists() or (root / "AGENTS.md").exists():
        found.append(CODEX)
    return tuple(found) or AGENTS


def user_hook_file(agent: str) -> Path:
    if agent == CLAUDE:
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "hooks.json"


def command_source() -> str:
    claude = os.environ.get("CLAUDE_CODE_CHILD_SESSION") == "1" or os.environ.get("CLAUDECODE") == "1"
    codex = bool(os.environ.get("CODEX_THREAD_ID"))
    if claude == codex:
        return "unknown"
    return CLAUDE if claude else CODEX


def compact_output(verbose: bool = False) -> bool:
    return not verbose and command_source() != "unknown"


def absolute_command(event: str = "stop") -> str:
    stable = Path.home() / ".local" / "bin" / "vibe-engine"
    found = shutil.which("vibe-engine")
    try:
        executable = str(stable) if stable.exists() else found
    except OSError:
        executable = found
    if executable:
        return f"{shlex.quote(executable)} hook {event}"
    return f"{shlex.quote(sys.executable)} -m vibe_engine.cli hook {event}"


def _is_ours(command: object, event: str = "Stop", command_word: str | None = None) -> bool:
    word = command_word or HOOK_WORDS[event]
    return isinstance(command, str) and ("vibe-engine" in command or "-m vibe_engine.cli" in command) and word in command


def _load(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def hook_entries(path: Path, event: str, command_word: str | None = None, matcher: str | None = None) -> list[tuple[int, int, dict, dict]]:
    return _entries(_load(path) or {}, event, command_word, matcher)


def _entries(data: dict, event: str, command_word: str | None = None, matcher: str | None = None) -> list[tuple[int, int, dict, dict]]:
    hooks = data.get("hooks")
    groups = hooks.get(event) if isinstance(hooks, dict) else None
    found = []
    for group_index, group in enumerate(groups if isinstance(groups, list) else []):
        entries = group.get("hooks") if isinstance(group, dict) else None
        if matcher is not None and (not isinstance(group, dict) or group.get("matcher") != matcher):
            continue
        for handler_index, entry in enumerate(entries if isinstance(entries, list) else []):
            if isinstance(entry, dict) and _is_ours(entry.get("command"), event, command_word):
                found.append((group_index, handler_index, group, entry))
    return found


def hook_state(path: Path, event: str = "Stop") -> HookState:
    data = _load(path)
    if data is None:
        return HookState(None)
    entries = _entries(data, event)
    return HookState(True, entries[0][3]["command"]) if entries else HookState(False)


CODEX_DESCRIPTION = "vibe-engine：agent 结束前运行检查"


def hook_group(agent: str, command: str, event: str, matcher: str | None) -> dict:
    timeout = TIMEOUT if event == "Stop" else PROMPT_TIMEOUT
    if event == "PreToolUse" and matcher == PREPARE_MATCHER:
        timeout = PREPARE_TIMEOUT
    entry: dict = {"type": "command", "command": command, "timeout": timeout}
    if agent == CODEX and event == "Stop":
        entry["statusMessage"] = STATUS
    return {"matcher": matcher, "hooks": [entry]} if matcher else {"hooks": [entry]}


def project_groups(agent: str) -> dict[str, list[dict]]:
    matchers = {"PostToolUse": EDIT_MATCHER, "PreToolUse": "Skill", "UserPromptExpansion": "|".join(CORE_SKILLS)}
    groups = {
        event: [hook_group(agent, f"vibe-engine {command}", event, matchers.get(event))]
        for event, command in HOOK_WORDS.items() if event not in matchers or agent == CLAUDE
    }
    if agent == CLAUDE:
        groups["PreToolUse"].append(hook_group(agent, PREPARE_COMMAND, "PreToolUse", PREPARE_MATCHER))
        groups["UserPromptExpansion"].append(hook_group(agent, "vibe-engine hook skill", "UserPromptExpansion", MIGRATION_SKILL))
    return groups


def ensure_hook(path: Path, agent: str, command: str, event: str = "Stop", dry_run: bool = False, matcher: str | None = None, command_word: str | None = None) -> str:
    data = _load(path)
    label = str(path)
    name = event
    manual = f"{label} 无法读取、无法解析或结构不对，没有修改；请手动加入 {name} 钩子：{command}"
    if data is None:
        return manual
    entries = _entries(data, event, command_word, matcher)
    if entries:
        existing = entries[0][3]["command"]
        same = "已接入" if existing == command else f"已接入（命令是 {existing}，没有改）"
        return f"{label}：{name} {same}"
    hooks = data.setdefault("hooks", {})
    groups = hooks.setdefault(event, []) if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        return manual
    groups.append(hook_group(agent, command, event, matcher))
    if agent == CODEX and "description" not in data:
        data = {"description": CODEX_DESCRIPTION, **data}
    if dry_run:
        return f"{label}：将加入 {name} 钩子（试运行，没有写入）"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return f"{label}：已加入 {name} 钩子"


def ensure_hooks(
    path: Path,
    agent: str,
    stop_command: str,
    prompt_command: str,
    dry_run: bool = False,
    session_command: str | None = None,
    edit_command: str | None = None,
) -> list[str]:
    lines = [
        ensure_hook(path, agent, stop_command, "Stop", dry_run),
        ensure_hook(path, agent, prompt_command, "UserPromptSubmit", dry_run),
    ]
    if session_command:
        lines.append(ensure_hook(path, agent, session_command, "SessionStart", dry_run))
    if edit_command and agent in EDIT_AGENTS:
        lines.append(ensure_hook(path, agent, edit_command, "PostToolUse", dry_run, EDIT_MATCHER))
    if agent == CLAUDE:
        command = "vibe-engine hook skill" if stop_command == BARE_COMMAND else absolute_command("skill")
        lines.append(ensure_hook(path, agent, command, "PreToolUse", dry_run, "Skill", "hook skill"))
        prepare = PREPARE_COMMAND if stop_command == BARE_COMMAND else absolute_command("prepare")
        lines.append(ensure_hook(path, agent, prepare, "PreToolUse", dry_run, PREPARE_MATCHER, "hook prepare"))
        lines.append(ensure_hook(path, agent, command, "UserPromptExpansion", dry_run, "|".join(CORE_SKILLS), "hook skill"))
        lines.append(ensure_hook(path, agent, command, "UserPromptExpansion", dry_run, MIGRATION_SKILL, "hook skill"))
    return lines


def install_user(agents: tuple[str, ...], dry_run: bool = False) -> list[str]:
    command = absolute_command()
    lines = [f"钩子命令：{command}"]
    for agent in agents:
        lines += ensure_hooks(user_hook_file(agent), agent, command, absolute_command("prompt"), dry_run, absolute_command("session"), absolute_command("edit"))
    if CODEX in agents:
        lines.append("Codex 要先审查并信任这个钩子：CLI 里运行 /hooks，桌面应用在 设置 > 钩子；定义改动后要重新信任。")
    lines.append("用户级钩子对所有仓生效，没有 engine.toml 的仓里它什么都不做。")
    return lines


def bare_command_findable() -> bool:
    return shutil.which("vibe-engine", path=MINIMAL_PATH) is not None
