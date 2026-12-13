from __future__ import annotations

import os
import re
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

from .messages import tr
from . import __version__, agents, astgrep, baseline, codex_status, events, freeze, onboarding, term
from .checks import mypy, tsc
from .config import BASELINE_NAME, Config, shared_path
from .files import discover, git, in_work_tree


def _line(ok: bool, text: str) -> str:
    return f"  {tr('Ready') if ok else tr('Missing')}  {text}"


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
        return result("skipped", tr("Not a Git repository. Run git init, then vibe-engine init."), command="git init")
    git_root = Path(top.stdout.strip())
    try:
        located = _active_hooks(git_root)
        if located is None:
            return result("unknown", tr("Cannot locate the active Git hook directory."))
        folder, names = located
        target = folder / "pre-commit"
        text = _hook_text(target)
        shared = git_root / ".githooks" / "pre-commit"
        framework = git_root / ".pre-commit-config.yaml"
        framework_entry = onboarding.framework_commit(framework)
        direct_entry = onboarding.direct_commit(text)
        framework_hook = "pre_commit" in text and "hook-impl" in text and "--config=.pre-commit-config.yaml" in text
        if "pre-commit" in names and (direct_entry or (framework_hook and framework_entry)):
            return result("active", tr("Active Git hook · {0}").format(target), configured=True)
        shared_entry = onboarding.direct_commit(_hook_text(shared))
        configured = direct_entry or shared_entry or framework_entry
        if target.is_file():
            return result("inactive", tr("Check execute permissions and the commit command in {0}.").format(target), configured=configured)
        if framework.is_file():
            return result("inactive", tr("Confirm pre-commit includes vibe-engine and the hooks are installed."), configured=configured)
        hooks_path = git(git_root, "config", "--get", "core.hooksPath")
        if shared_entry and os.access(shared, os.X_OK) and not names and hooks_path.returncode == 1:
            return result("inactive", tr("This clone has not enabled .githooks/pre-commit."), configured=True,
                          command="git config core.hooksPath .githooks")
        return result("inactive", tr("Install the commit check in the active Git hook directory {0}.").format(folder), configured=configured)
    except OSError:
        return result("unknown", tr("Cannot read Git hooks or configuration."))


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
            return {"status": "unknown", "detail": tr("Cannot locate the active commit-msg hook.")}
        folder, names = active
        target = folder / "commit-msg"
        if "commit-msg" not in names:
            detail = tr("Check execute permissions for {0}.").format(target) if target.is_file() else tr("Missing {0}. Run init or install manually.").format(target)
            return {"status": "inactive", "detail": detail}
        text = _hook_text(target)
        template = _template("commit-msg")
        if text == template:
            return {"status": "active", "detail": tr("Active Git hook · {0}").format(target)}
        if _framework_message_hook(text):
            shared = root / ".githooks" / "commit-msg"
            framework = root / ".pre-commit-config.yaml"
            if onboarding.framework_commit_message(framework) and os.access(shared, os.X_OK) and _hook_text(shared) == template:
                return {"status": "active", "detail": tr("Commit title check configured in pre-commit · {0}").format(target)}
            return {"status": "inactive", "detail": tr("Check pre-commit commit-msg settings and .githooks/commit-msg permissions.")}
        return {"status": "unknown", "detail": tr("Confirm {0} checks commit titles.").format(target)}
    except OSError:
        return {"status": "unknown", "detail": tr("Cannot read commit-msg hook or configuration.")}


def _agent_notes(hooks: list[dict]) -> list[dict[str, str]]:
    found = []
    for agent in agents.AGENTS:
        for row in hooks:
            if row["agent"] == agent and row["event"] == "Stop" and row["present"] is None:
                scope = tr("user") if row["scope"] == "user" else tr("project")
                found.append(_item("warning", tr("Cannot verify {0} hooks at {1} scope").format(agent, scope), tr("Check hook file permissions and JSON syntax.")))
        present = [row for row in hooks if row["agent"] == agent and row["present"]]
        stops = [row for row in present if row["event"] == "Stop"]
        if not stops:
            continue
        configured = {row["event"] for row in present}
        if "UserPromptSubmit" not in configured:
            found.append(_item("warning", tr("{0} lacks a UserPromptSubmit hook").format(agent), tr("Stop will check all uncommitted changes. Run init or install-hooks.")))
        if "SessionStart" not in configured:
            found.append(_item("warning", tr("{0} lacks a SessionStart hook").format(agent), tr("Run init or install-hooks to show rules on startup.")))
        if len(stops) > 1:
            found.append(_item("warning", tr("{0} has project and user hooks. Keep one to avoid duplicate checks.").format(agent)))
    if all(row["present"] is False for row in hooks if row["event"] == "Stop"):
        found.append(_item("warning", tr("No hooks configured"), tr("Use init for project checks or install-hooks for user-level checks.")))
    if any(row["bare"] for row in hooks) and not agents.bare_command_findable():
        found.append(_item("warning", tr("Hooks use PATH to locate vibe-engine. Desktop apps may have a different PATH."),
                           tr("If the command is missing, add its directory to PATH or use vibe-engine install-hooks for absolute paths. Keep one scope per agent.")))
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


def _type_version_notes(root: Path, tools: list[dict[str, str]], has_baseline: bool) -> list[str]:
    if not has_baseline:
        return []
    try:
        recorded = baseline.recorded_tools((root / BASELINE_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return []
    labels = {"mypy": "Mypy", "tsc": "TypeScript"}
    notes = []
    for tool in tools:
        name, version = tool["name"], tool["version"]
        previous = recorded.get(name)
        if name not in labels or not version or not isinstance(previous, str) or not previous or previous == version:
            continue
        notes.append(
            tr("{0} changed from {1} to {2}. Review diagnostics before running vibe-engine baseline --rule {3}:.").format(labels[name], previous, version, name)
        )
    return notes


def diagnose(config: Config, *, counts: dict[str, int] | None = None, recorded: list[dict] | None = None) -> dict:
    if counts is None:
        counts = {name: len(paths) for name, paths in discover(config).items()}
    if recorded is None:
        recorded = events.load(config.root)
    stored = baseline.load(config.root)
    hooks = hook_checks(config)
    expected = expected_agents(config)
    active_hooks = [row for row in hooks if row["agent"] in expected]
    agent_notes = _agent_notes(active_hooks) if expected else []
    seen = {agent: max((str(row.get("at", "")) for row in recorded if row.get("agent") == agent and row.get("gate", "hook") == "hook"), default="") for agent in agents.AGENTS}
    codex = codex_status.inspect(config.root)
    codex_notes = []
    if agents.CODEX in expected and (task := codex_status.todo(codex)):
        codex_notes.append(_item("warning", task))
    if any(row["agent"] == agents.CODEX and row["event"] == "Stop" and row["present"] for row in active_hooks) and not seen[agents.CODEX]:
        codex_notes.append(_item("warning", tr("No Codex stop events in local history.")))
    skills = skill_checks(config)
    warnings = [*missing_references(config), *feature_map_problems(config), *shared_warnings(config), *expired_freezes(config), *_stale_skill_notes(skills)]
    tasks = onboarding.tasks(config, has_baseline=stored is not None, python_files=bool(counts.get("python")),
                             include_ci=in_work_tree(config.root))
    tools = tool_checks(config, counts)
    warnings.extend(_type_version_notes(config.root, tools, stored is not None))
    warnings.extend(onboarding.ci_branch_warnings(config))
    missing = [item for item in tools if item["status"] == "missing"]
    commit = commit_gate(config.root)
    commit_msg = _commit_message_gate(config.root) if config.init_commit_msg is True else None
    workflow = _workflow_status(config)
    ci = onboarding.ci_gate(config)
    if commit["status"] == "skipped" and ci["status"] == "missing":
        ci = {"status": "skipped", "detail": commit["detail"]}
    has_stop = any(row["event"] == "Stop" and row["present"] for row in active_hooks)
    unknown_stop = any(row["event"] == "Stop" and row["present"] is None for row in active_hooks)
    hook_status = "skipped" if expected == () else "configured" if has_stop else "unknown" if unknown_stop else "missing"
    items = [*(_item("serious", tr("Required tool missing · {0}").format(tool['name']), tool["detail"]) for tool in missing)]
    if commit["status"] != "active":
        items.append(_item("serious" if commit["status"] == "inactive" else "warning", tr("Local commit gate"), commit["detail"], commit["command"]))
    if commit_msg and commit_msg["status"] != "active":
        items.append(_item("warning", tr("Commit titles"), commit_msg["detail"]))
    if ci["status"] == "unknown":
        items.append(_item("warning", tr("Check CI integration"), ci["detail"]))
    if workflow["mode"] != "off" and not workflow["pre_push"]:
        items.append(_item("warning", tr("Git push gate unconfirmed"), tr("Run init or update the active pre-push hook.")))
    items.extend([*agent_notes, *codex_notes, *(_item("warning", warning) for warning in warnings)])
    items.extend(_item("info" if task.optional else "warning", task.text, command=task.command) for task in tasks)
    return {
        "status": "broken" if missing or commit["status"] == "inactive" else "attention" if any(item["level"] != "info" for item in items) else "ok",
        "engine": {"version": __version__, "python": f"{sys.version_info.major}.{sys.version_info.minor}"},
        "languages": {name: counts.get(name, 0) for name in config.languages},
        "codex": codex, "codex_notes": codex_notes, "agent_notes": agent_notes,
        "tools": tools, "hooks": hooks, "agents": list(expected), "skills": skills, "last_hook": seen,
        "gates": {
            "hook": {"status": hook_status, "detail": tr("Agent configuration and local execution history.")},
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


def expected_agents(config: Config) -> tuple[str, ...]:
    return config.init_agents if config.init_agents is not None else agents.detect_agents(config.root)


def _agent_lines(hooks: list[dict], notes: list[dict[str, str]], expected: tuple[str, ...]) -> list[str]:
    lines = [tr("Agent hooks · checks at stop")]
    for agent in agents.AGENTS:
        stops = [row for row in hooks if row["agent"] == agent and row["event"] == "Stop"]
        if agent not in expected and all(row["present"] is False for row in stops):
            continue
        scopes = {row["scope"] for row in stops if row["present"]}
        where = [label for scope, label in (("project", tr("project")), ("user", tr("user"))) if scope in scopes]
        if not where and any(row["present"] is None for row in stops):
            lines.append(tr("  Unknown  {0}: cannot verify setup").format(agent))
        else:
            lines.append(_line(bool(where), tr("{0}: {1}").format(agent, tr(" and ").join(where) + tr(" scope active") if where else tr("not configured"))))
    return [*lines, *("        " + _item_text(item) for item in notes)]


def agent_lines(config: Config) -> list[str]:
    hooks = hook_checks(config)
    return _agent_lines(hooks, _agent_notes(hooks), expected_agents(config))


def _item_text(item: dict[str, str]) -> str:
    return " · ".join(value for value in (item["title"], item["detail"], item["command"]) if value)


_WEB_URL = re.compile(r"https?://[^\s<>`]+", re.IGNORECASE)
PATH_REFERENCE = re.compile(r"[\w.@-]+(?:/[\w.@-]+)+\.(?:py|ts|tsx|js|jsx|mjs|sh|md|toml|json|yml|yaml)\b")


def expired_freezes(config: Config) -> list[str]:
    now = freeze.today()
    return [tr("Expired freeze: {0} ({1})").format(', '.join(item.paths), item.until) for item in config.frozen if not item.active(now)]


def missing_references(config: Config) -> list[str]:
    advice = [(f"banned:{item.api}", item.instead) for item in config.banned]
    advice += [(f"boundary:{item.source}", item.instead) for item in config.boundaries]
    advice += [(item.rule, item.instead) for item in config.guidance]
    found = []
    for rule, text in advice:
        for reference in PATH_REFERENCE.findall(_WEB_URL.sub(" ", text)):
            if not (config.root / reference).exists():
                found.append(tr("Guidance for {0} references missing file {1}").format(rule, reference))
    return found


FEATURE_MAP = "docs/feature-map.md"
MAP_COMMAND = re.compile(r"验证命令[:：]\s*`([^`]+)`")
MAP_ENTRY = re.compile(r"入口[:：]\s*`([^`]+)`")
FILE_LIKE = re.compile(r"^[\w./@-]+\.\w+$")


def feature_map_problems(config: Config) -> list[str]:
    verified = [command for command in config.commands if command.verify]
    path = config.root / FEATURE_MAP
    if not path.is_file():
        return [tr("{0} verification commands but no {1}. Run vibe-engine init for a template.").format(len(verified), FEATURE_MAP)] if verified else []
    text = re.sub(r"^## 示例.*?(?=^## |\Z)", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE | re.DOTALL)
    named = set(MAP_COMMAND.findall(text))
    known = {command.name for command in config.commands}
    found = [tr("{0} references unknown verification command {1}").format(FEATURE_MAP, name) for name in sorted(named - known)]
    found += [tr("Verification {0} missing in {1}. Add a feature section for {2}.").format(command.name, FEATURE_MAP, command.name) for command in verified if command.name not in named]
    for entry in MAP_ENTRY.findall(text):
        if FILE_LIKE.match(entry) and not (config.root / entry).exists():
            found.append(tr("Entry point {1} listed in {0} is missing").format(FEATURE_MAP, entry))
    return found


def _stale_skill_notes(skills: list[dict]) -> list[str]:
    return [
        tr("{0} differs from the current template. Run vibe-engine init to overwrite local edits.").format(item['path'])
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
            found.append(tr("Shared rules {0} are outside this repository. Move them inside or use a preset for CI.").format(ref))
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
        head = f"{name} {version or ''}".strip()
        detail = tr("{0} ({1})").format(head, location) if location else head
        if not installed:
            detail = tr("{0}: {1}. Install with pip install {2}").format(name, tr('required') if needs[name] else tr('not needed'), package)
        status = "ready" if installed else ("missing" if needs[name] else "unused")
        found.append({"name": name, "status": status, "detail": _redact_home(detail), "version": version or "", "where": _redact_home(str(location)) if location else ""})
    checkers = (("mypy", "Mypy", config.mypy.enabled, mypy), ("tsc", "TypeScript", config.tsc.enabled, tsc))
    for name, label, enabled, checker in checkers:
        if not enabled:
            continue
        version = checker.version(config)
        invocation = shlex.join(checker.command(config))
        detail = (tr("{0} ({1})").format(f"{label} {version}", invocation) if version else
                  tr("{0} unavailable ({1}). Install {2} or set [{3}].command.").format(label, invocation, label, name))
        found.append({"name": name, "status": "ready" if version else "missing", "detail": _redact_home(detail),
                      "version": version or "", "where": _redact_home(invocation)})
    return found


def _table(headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> list[str]:
    widths = [max(term.display_width(cell) for cell in column) for column in zip(headers, *rows)]
    return ["  " + "  ".join(term.ljust(cell, width) for cell, width in zip(row, widths[:-1])) + f"  {row[-1]}"
            for row in (headers, *rows)]


def _tool_lines(tools: list[dict[str, str]]) -> list[str]:
    status = {"ready": tr("Ready"), "missing": tr("Missing"), "unused": tr("Unused")}
    rows = []
    for item in tools:
        name = "Mypy" if item["name"] == "mypy" else item["name"]
        detail = item["detail"].removeprefix(name).lstrip(" ：:")
        rows.append((name, status[item["status"]], detail or "—"))
    return [tr("Tools"), *_table((tr("Tool"), tr("Status"), tr("Version / path or notes")), rows)]


def _codex_lines(codex: dict, notes: list[dict[str, str]]) -> list[str]:
    lines = []
    if codex["hooks"]:
        flag = {True: tr("Enabled"), False: tr("Disabled"), None: tr("Unknown")}.get(codex["enabled"], tr("Unknown"))
        labels = {"trusted": tr("Trusted"), "untrusted": tr("Untrusted"), "unknown": tr("Unknown"), "unreviewed": tr("Unreviewed"), "disabled": tr("Inactive"), "mismatch": tr("Definition or version mismatch")}
        rows = [({"project": tr("project"), "user": tr("user")}.get(row["scope"], tr("Unknown scope")), row["event"], labels[row["status"]])
                for row in codex["hooks"]]
        lines += [
            tr("  Hooks: {0}. Project trust: {1}").format(flag, labels[codex["project"]]),
            *_table((tr("Scope"), tr("Event"), tr("Review state")), rows),
        ]
    lines.extend(f"  - {_item_text(item)}" for item in notes)
    return [tr("Codex hook review"), *lines] if lines else []


def report(config: Config, *, data: dict | None = None) -> tuple[list[str], bool]:
    if data is None:
        data = diagnose(config)
    ok = data["status"] != "broken"
    missing = any(tool["status"] == "missing" for tool in data["tools"])
    summary = tr("Required tools missing. Checks may fail.") if missing else tr("All required tools available")
    stored = data["baseline"]
    baseline_text = tr("{0} existing findings").format(stored['count']) if stored["present"] else tr("No baseline. Run vibe-engine baseline.")
    engine = data["engine"]
    lines = [
        f"vibe-engine {engine['version']} · Python {engine['python']}",
        tr("Project: {0}").format(config.root),
        tr("Files by language: ") + tr(", ").join(f"{name} {count}" for name, count in data["languages"].items()),
        summary,
        "", *_tool_lines(data["tools"]),
        "", *_agent_lines(data["hooks"], data["agent_notes"], tuple(data["agents"])),
    ]
    if codex := _codex_lines(data["codex"], data["codex_notes"]):
        lines += ["", *codex]
    lines += ["", tr("Baseline: {0}").format(baseline_text), "", tr("Check gates")]
    statuses = {"active": tr("Active"), "inactive": tr("Needs attention"), "configured": tr("Configured gate"), "missing": tr("Not configured"),
                "unknown": tr("Unknown"), "skipped": tr("Skipped")}
    for key, label in (("hook", tr("Agent stop")), ("commit", tr("Local commit")), ("ci", "CI")):
        gate = data["gates"][key]
        lines.append(f"  {label} · {statuses[gate['status']]} · {gate['detail']}")
    if commit_msg := data["gates"].get("commit_msg"):
        lines.append(tr("  Commit title check · {0} · {1}").format(statuses[commit_msg['status']], commit_msg['detail']))
    workflow = data["git_workflow"]
    if workflow["mode"] != "off":
        edit = tr("Configured gate") if workflow["claude_edit"] else tr("Not configured")
        push = tr("Active") if workflow["pre_push"] else tr("Unconfirmed")
        lines.append(tr("Git workflow · {0} · {1}/{2} · Claude pre-edit {3} · pre-push {4}").format(workflow['mode'], workflow['remote'], workflow['base'], edit, push))
        lines.append(tr("  Pre-edit checks cover Claude file edits. Other tools rely on the push gate."))
    if data["warnings"]:
        lines += ["", tr("Configuration warnings"), *(f"  - {warning}" for warning in data["warnings"])]
    if data["tasks"] or data["gates"]["commit"]["command"]:
        lines += ["", tr("Next steps"), *(f"  - {task}" for task in data["tasks"])]
        if command := data["gates"]["commit"]["command"]:
            lines.append(tr("  - Enable local commit gate: {0}").format(command))
    return lines, ok
