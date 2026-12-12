from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import nullcontext
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .messages import tr
from . import engine_dir, touch
from .config import BASELINE_NAME, Command, Config
from .files import all_files, write_atomic
from .install_state import locked

EVIDENCE_DIR = str(Path(BASELINE_NAME).parent / "evidence")
GENERATED_MANIFEST = "vibe-engine-generated.json"
TAIL = 6


@lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> re.Pattern:
    out = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index) and (index == 0 or pattern[index - 1] == "/"):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif pattern[index] == "*":
            out.append(".*")
            index += 1
        elif pattern[index] == "?":
            out.append(".")
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(out), re.DOTALL)


def glob_match(path: str, pattern: str) -> bool:
    return _glob_regex(pattern).fullmatch(path) is not None


def matches(command: Command, rel: str) -> bool:
    return any(glob_match(rel, pattern) for pattern in command.files)


def covered_files(config: Config, command: Command) -> list[str]:
    return [rel for rel in all_files(config.root, config.staged_paths) if matches(command, rel)]


def _content_hash(path: Path) -> str:
    found = hashlib.sha1()
    try:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                found.update(block)
    except OSError:
        return ""
    return found.hexdigest()


def digest(config: Config, command: Command) -> str:
    files = covered_files(config, command)
    if not files:
        return ""
    total = hashlib.sha1()
    for rel in files:
        total.update(rel.encode("utf-8") + b"\0" + _content_hash(config.root / rel).encode("ascii") + b"\0")
    return total.hexdigest()


def no_coverage(command: Command) -> str:
    return tr("No files matched for verification {0}: {1}. Check repository-relative paths or globs.").format(command.name, ', '.join(command.files))


def _target(root: Path, name: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:60]
    short = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    return root / EVIDENCE_DIR / f"{safe}-{short}.json"


CHANGED_DURING_RUN = "Covered files changed during verification. Retry when stable. Verification commands must leave covered files unchanged."


def write(
    config: Config, command: Command, output: str, seconds: float, checked: str, record_to: Path | None = None,
    *, commit_tree: str | None = None,
) -> None:
    home = (record_to or config.root).resolve()
    target = _target(home, command.name)
    record = {
        "command": command.name,
        "run": command.run,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "head": touch.head(home),
        "digest": checked,
        "seconds": round(seconds, 1),
        "tail": output.strip().splitlines()[-TAIL:],
    }
    if commit_tree is not None:
        record["commit_tree"] = commit_tree
    content = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    admin = engine_dir.managed_admin(home)
    if admin is None:
        engine_dir.ensure_ignore(home)
        write_atomic(target, content)
    else:
        _write_managed(home, admin, target, content)


def _generated_digest(root: Path, name: str) -> str:
    try:
        path = root.resolve() / EVIDENCE_DIR / name
        if not path.is_symlink() and path.resolve() == path and path.is_file():
            return hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, RuntimeError):
        pass
    return ""


def generated(root: Path, admin: Path) -> dict[str, str]:
    manifest = admin / GENERATED_MANIFEST
    try:
        if manifest.is_symlink() or not manifest.is_file():
            return {}
        rows = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(rows, dict):
        return {}
    return {name: digest for name, digest in rows.items() if re.fullmatch(r"[a-zA-Z0-9._-]+-[a-f0-9]{8}\.json", name)
            and isinstance(digest, str) and digest and digest == _generated_digest(root, name)}


def _write_managed(home: Path, admin: Path, target: Path, content: bytes) -> None:
    with locked(admin):
        known = generated(home, admin)
        claim = target.resolve() == target and (target.name in known or not os.path.lexists(target))
        engine_dir.ensure_ignore(home)
        write_atomic(target, content)
        if claim:
            known[target.name] = hashlib.sha256(content).hexdigest()
            write_atomic(admin / GENERATED_MANIFEST, json.dumps(known), mode=0o600)


def settle(
    config: Config,
    command: Command,
    before: str,
    passed: bool,
    timed_out: bool,
    output: str,
    seconds: float,
    record_to: Path | None = None,
    *,
    record_evidence: bool = True,
    commit_tree: str | None = None,
) -> str | None:
    home = record_to or config.root
    after = digest(config, command)
    if passed:
        if after != before:
            return tr(CHANGED_DURING_RUN)
        if not before:
            return no_coverage(command)
        if record_evidence:
            write(config, command, output, seconds, before, home, commit_tree=commit_tree)
        return None
    if record_evidence and not timed_out:
        _discard(home, command.name, before, after)
    return None


def _discard(home: Path, name: str, before: str, after: str) -> None:
    admin = engine_dir.managed_admin(home)
    with locked(admin) if admin is not None else nullcontext():
        record = load(home, name)
        if not record or record.get("digest") not in (before, after):
            return
        _target(home, name).unlink(missing_ok=True)
        if admin is not None:
            manifest = admin / GENERATED_MANIFEST
            if not manifest.is_symlink() and manifest.is_file():
                write_atomic(manifest, json.dumps(generated(home, admin)), mode=0o600)


def load(root: Path, name: str) -> dict | None:
    try:
        data = json.loads(_target(root, name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("command") == name else None


def is_fresh(config: Config, command: Command) -> bool:
    record = load(config.root, command.name)
    return _matches(config, command, record)


def _matches(config: Config, command: Command, record: dict | None) -> bool:
    if not record or record.get("run") != command.run:
        return False
    current = digest(config, command)
    return bool(current) and record.get("digest") == current


def reusable_commit(config: Config, command: Command, home: Path, tree: str) -> bool:
    record = load(home, command.name)
    return bool(record and record.get("commit_tree") == tree and record.get("head") == touch.head(home)
                and _matches(config, command, record))


def stale(config: Config, touched: set[str] | None, ran: set[str]) -> list[Command]:
    found = []
    for command in config.commands:
        if not command.verify or command.name in ran or command.defers_hook_evidence:
            continue
        if touched is not None and not any(matches(command, rel) for rel in touched):
            continue
        if not is_fresh(config, command):
            found.append(command)
    return found
