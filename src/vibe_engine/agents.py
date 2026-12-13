from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from .messages import tr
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
MINIMAL_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
SKILL_DIRS = {CLAUDE: ".claude/skills", CODEX: ".agents/skills"}
CORE_SKILLS = ("correction-to-rule", "verify-feature")
MIGRATION_SKILL = "package-manager-migration"
SKILL_NAMES = (*CORE_SKILLS, MIGRATION_SKILL)


def skill_path(agent: str, name: str) -> str:
    return f"{SKILL_DIRS[agent]}/{name}/SKILL.md"

HOOK_FILES = {CLAUDE: ".claude/settings.json", CODEX: ".codex/hooks.json"}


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
        raise ValueError(tr("--agents accepts {0}, got {1}").format(', '.join(AGENTS), value))
    return tuple(dict.fromkeys(names))


def installed_agents() -> tuple[str, ...]:
    return tuple(agent for agent in AGENTS if shutil.which(agent))


def detect_agents(root: Path) -> tuple[str, ...]:
    found = []
    if (root / ".claude").exists() or (root / "CLAUDE.md").exists():
        found.append(CLAUDE)
    if (root / ".codex").exists() or (root / ".agents").exists() or (root / "AGENTS.md").exists():
        found.append(CODEX)
    return tuple(found) or installed_agents()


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


def _running_binary() -> str | None:
    current = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if current is None or current.name != "vibe-engine" or not current.is_file():
        return None
    resolved = current.resolve()
    return None if ".venv" in resolved.parts else str(resolved)


def absolute_command(event: str = "stop") -> str:
    stable = Path.home() / ".local" / "bin" / "vibe-engine"
    try:
        fallback = str(stable) if stable.exists() else None
    except OSError:
        fallback = None
    executable = _running_binary() or fallback or shutil.which("vibe-engine")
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


CODEX_DESCRIPTION = "vibe-engine: run checks before the agent stops"


def hook_group(agent: str, command: str, event: str, matcher: str | None) -> dict:
    timeout = TIMEOUT if event == "Stop" else PROMPT_TIMEOUT
    if event == "PreToolUse" and matcher == PREPARE_MATCHER:
        timeout = PREPARE_TIMEOUT
    entry: dict = {"type": "command", "command": command, "timeout": timeout}
    if agent == CODEX and event == "Stop":
        entry["statusMessage"] = tr("vibe-engine check")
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


ADDED = "added"
PREVIEW = "preview"
CONFIGURED = "configured"
NOTE = "note"


def ensure_hook(path: Path, agent: str, command: str, event: str = "Stop", dry_run: bool = False, matcher: str | None = None, command_word: str | None = None) -> tuple[str, str]:
    data = _load(path)
    manual = tr("Cannot read or parse {0}. Add {1} hook manually: {2}").format(path, event, command)
    if data is None:
        return NOTE, manual
    entries = _entries(data, event, command_word, matcher)
    if entries:
        existing = entries[0][3]["command"]
        if existing == command:
            return CONFIGURED, event
        return NOTE, tr("{0}: {1}").format(path, f"{event} {tr('Kept existing command {0}').format(existing)}")
    hooks = data.setdefault("hooks", {})
    groups = hooks.setdefault(event, []) if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        return NOTE, manual
    groups.append(hook_group(agent, command, event, matcher))
    if agent == CODEX and "description" not in data:
        data = {"description": CODEX_DESCRIPTION, **data}
    if dry_run:
        return PREVIEW, event
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return ADDED, event


def _summarize(label: str, results: list[tuple[str, str]]) -> list[str]:
    events = {status: list(dict.fromkeys(detail for kind, detail in results if kind == status)) for status in (ADDED, PREVIEW, CONFIGURED)}
    parts = []
    if events[ADDED]:
        parts.append(tr("added {0} hook events").format(len(events[ADDED])))
    if events[PREVIEW]:
        parts.append(tr("would add {0} hook events (preview only)").format(len(events[PREVIEW])))
    if events[CONFIGURED]:
        parts.append(tr("{0} hook events already configured").format(len(events[CONFIGURED])))
    lines = [tr("{0}: {1}").format(label, tr(", ").join(parts))] if parts else []
    return lines + [detail for kind, detail in results if kind == NOTE]


def ensure_hooks(
    path: Path,
    agent: str,
    stop_command: str,
    prompt_command: str,
    dry_run: bool = False,
    session_command: str | None = None,
    edit_command: str | None = None,
    label: str | None = None,
) -> list[str]:
    results = [
        ensure_hook(path, agent, stop_command, "Stop", dry_run),
        ensure_hook(path, agent, prompt_command, "UserPromptSubmit", dry_run),
    ]
    if session_command:
        results.append(ensure_hook(path, agent, session_command, "SessionStart", dry_run))
    if edit_command and agent in EDIT_AGENTS:
        results.append(ensure_hook(path, agent, edit_command, "PostToolUse", dry_run, EDIT_MATCHER))
    if agent == CLAUDE:
        command = "vibe-engine hook skill" if stop_command == BARE_COMMAND else absolute_command("skill")
        results.append(ensure_hook(path, agent, command, "PreToolUse", dry_run, "Skill", "hook skill"))
        prepare = PREPARE_COMMAND if stop_command == BARE_COMMAND else absolute_command("prepare")
        results.append(ensure_hook(path, agent, prepare, "PreToolUse", dry_run, PREPARE_MATCHER, "hook prepare"))
        results.append(ensure_hook(path, agent, command, "UserPromptExpansion", dry_run, "|".join(CORE_SKILLS), "hook skill"))
        results.append(ensure_hook(path, agent, command, "UserPromptExpansion", dry_run, MIGRATION_SKILL, "hook skill"))
    return _summarize(label or str(path), results)


def install_user(agents: tuple[str, ...], dry_run: bool = False) -> list[str]:
    command = absolute_command()
    lines = [tr("Hook command: {0}").format(command)]
    for agent in agents:
        lines += ensure_hooks(user_hook_file(agent), agent, command, absolute_command("prompt"), dry_run, absolute_command("session"), absolute_command("edit"))
    if CODEX in agents:
        lines.append(tr("Review Codex hooks with /hooks or Settings > Hooks and renew trust after changes."))
    lines.append(tr("User hooks apply to all repositories with engine.toml."))
    return lines


def bare_command_findable() -> bool:
    return shutil.which("vibe-engine", path=MINIMAL_PATH) is not None
