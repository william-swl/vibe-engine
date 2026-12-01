from __future__ import annotations

import fcntl
import json
from datetime import datetime, timezone
from pathlib import Path

from . import agents, engine_dir
from .config import BASELINE_NAME
from .files import git, write_atomic

EVENTS_NAME = str(Path(BASELINE_NAME).parent / "events.jsonl")
MAX_BYTES = 4 * 1024 * 1024
KEEP_LINES = 6000


def _commit_path(root: Path) -> Path | None:
    result = git(root, "rev-parse", "--git-path", "vibe-engine-events.jsonl")
    return root / result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def record(root: Path, event: dict) -> None:
    target: Path | None
    admin = engine_dir.managed_admin(root)
    if admin is not None:
        target = admin / "vibe-engine-events.jsonl"
    elif event.get("gate") == "commit":
        target = _commit_path(root)
    else:
        target = root / EVENTS_NAME
    if target is None:
        return
    local = target == root / EVENTS_NAME
    try:
        if local:
            target.parent.mkdir(parents=True, exist_ok=True)
        lock = target.with_name(target.name + ".lock")
        with lock.open("a", encoding="utf-8") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            if local:
                engine_dir.ensure_ignore(root)
            entry = {"at": datetime.now(timezone.utc).isoformat(timespec="microseconds"), **event}
            with target.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            if target.stat().st_size > MAX_BYTES:
                lines = target.read_text(encoding="utf-8", errors="replace").splitlines()[-KEEP_LINES:]
                write_atomic(target, "\n".join(lines[-max(1, len(lines) // 2):]) + "\n")
    except OSError:
        return


def record_command(root: Path, name: str) -> None:
    record(root, {"kind": "command-use", "command": name, "agent": agents.command_source()})


def _counts(value: object) -> dict[str, int]:
    counts: dict[str, int] = {}
    if isinstance(value, dict):
        for rule, count in value.items():
            try:
                counts[rule] = int(count)
            except (TypeError, ValueError, OverflowError):
                continue
    return counts


def _load(target: Path, limit: int) -> list[dict]:
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        for field in ("at", "kind", "outcome"):
            if field in item and not isinstance(item[field], str):
                del item[field]
        for field in ("rules", "fixed"):
            if field in item:
                item[field] = _counts(item[field])
        found.append(item)
    return found


def load(root: Path, limit: int = KEEP_LINES) -> list[dict]:
    found = _load(root / EVENTS_NAME, limit)
    commit = _commit_path(root)
    if commit and commit.is_file():
        found.extend(_load(commit, limit))
        found.sort(key=lambda item: str(item.get("at", "")))
    return found[-limit:]
