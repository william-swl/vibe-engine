from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import agents
from .config import tomllib
from .messages import tr


def _table(parent: dict, name: str) -> dict:
    value = parent.get(name)
    return value if isinstance(value, dict) else {}


def _read_user_config() -> dict | None:
    path = agents.user_hook_file(agents.CODEX).with_name("config.toml")
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _fingerprint(label: str, group: dict, entry: dict) -> str | None:
    supported = {"type", "command", "timeout", "statusMessage", "async"}
    if entry.get("type") != "command" or entry.keys() - supported or group.keys() - {"matcher", "hooks"}:
        return None
    timeout = entry.get("timeout", 600)
    if type(timeout) is not int or timeout < 0:
        return None
    normalized = {**entry, "timeout": max(timeout, 1), "async": entry.get("async", False)}
    identity = {"event_name": label, "hooks": [normalized]}
    if label == "session_start" and group.get("matcher") and group["matcher"] != "*":
        identity["matcher"] = group["matcher"]
    elif group.get("matcher") not in (None, "", "*"):
        return None
    payload = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def inspect(root: Path) -> dict:
    user = _read_user_config()
    data = user or {}
    flag = _table(data, "features").get("hooks", True) if user is not None else None
    flag = flag if isinstance(flag, bool) else None
    projects = _table(data, "projects")
    resolved = root.resolve()
    project = "unknown"
    for directory in (resolved, *resolved.parents):
        trust = _table(projects, str(directory)).get("trust_level")
        if trust in ("trusted", "untrusted"):
            project = trust
            break
    state = _table(_table(data, "hooks"), "state")
    rows = []
    for scope, path in (("project", root / agents.HOOK_FILES[agents.CODEX]), ("user", agents.user_hook_file(agents.CODEX))):
        for event in ("Stop", "SessionStart", "UserPromptSubmit"):
            label = {"Stop": "stop", "SessionStart": "session_start", "UserPromptSubmit": "user_prompt_submit"}[event]
            for group_index, handler_index, group, entry in agents.hook_entries(path, event):
                key = f"{path.resolve()}:{label}:{group_index}:{handler_index}"
                stored = _table(state, key)
                fingerprint = _fingerprint(label, group, entry)
                trusted_hash = stored.get("trusted_hash")
                if flag is False or stored.get("enabled") is False:
                    status = "disabled"
                elif flag is None or fingerprint is None:
                    status = "unknown"
                elif trusted_hash is None:
                    status = "unreviewed"
                elif trusted_hash == fingerprint:
                    status = "trusted"
                else:
                    status = "mismatch"
                rows.append({"scope": scope, "event": event, "status": status})
    return {"enabled": flag, "project": project, "hooks": rows}


def todo(report: dict) -> str:
    hooks = report["hooks"]
    if not hooks:
        return ""
    project_ok = report["project"] == "trusted" or all(row["scope"] == "user" for row in hooks)
    if report["enabled"] is True and project_ok and all(row["status"] == "trusted" for row in hooks):
        return ""
    return tr("Codex reads .codex/hooks.json in trusted projects. Review hooks via /hooks or Settings > Hooks.")
