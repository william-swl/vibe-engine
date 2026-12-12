from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .messages import tr
from . import __version__, languages
from .config import BASELINE_NAME, ConfigError
from .files import write_atomic
from .model import Violation


@dataclass
class Comparison:
    new: list[Violation]
    allowed: Counter
    loose: int


def parse(text: str) -> Counter:
    try:
        data = json.loads(text)
        entries: Counter = Counter()
        for rule, paths in data.get("entries", {}).items():
            for path, fingerprints in paths.items():
                for fingerprint, count in fingerprints.items():
                    entries[(rule, path, fingerprint)] = int(count)
    except (ValueError, AttributeError, TypeError, OverflowError) as error:
        raise ConfigError(tr("Corrupt file {0}: {1}").format(BASELINE_NAME, error)) from error
    return +entries


SHARED_PREFIX = "extends:"


def tool_versions(names: tuple[str, ...] | None = None, shared: tuple[tuple[str, str], ...] = ()) -> dict[str, str]:
    return {
        "vibe-engine": __version__,
        **languages.tool_versions(names),
        **{f"{SHARED_PREFIX}{ref}": digest for ref, digest in shared},
    }


def recorded_tools(text: str | None) -> dict:
    try:
        tools = json.loads(text or "{}").get("tools", {})
    except (ValueError, AttributeError):
        return {}
    return tools if isinstance(tools, dict) else {}


def recorded_shared_rules(text: str | None) -> dict[str, list[str]]:
    try:
        found = json.loads(text or "{}").get("shared_rules", {})
    except (ValueError, AttributeError):
        return {}
    return found if isinstance(found, dict) else {}


def load(root: Path) -> Counter | None:
    path = root / BASELINE_NAME
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ConfigError(tr("Cannot read {0}: {1}").format(BASELINE_NAME, error)) from error
    return parse(text)


def save(
    root: Path,
    entries: Counter,
    names: tuple[str, ...] | None = None,
    shared: tuple[tuple[str, str], ...] = (),
    shared_rules: dict[str, list[str]] | None = None,
    *,
    mypy_version: str | None = None,
    tsc_version: str | None = None,
) -> None:
    nested: dict = {}
    for (rule, path, fingerprint), count in sorted(entries.items()):
        if count > 0:
            nested.setdefault(rule, {}).setdefault(path, {})[fingerprint] = count
    tools = tool_versions(names, shared)
    path = root / BASELINE_NAME
    try:
        previous = recorded_tools(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeError):
        previous = {}
    for name, version in (("mypy", mypy_version), ("tsc", tsc_version)):
        if recorded := version or previous.get(name):
            tools[name] = recorded
    document = {"version": 1, "tools": tools, "entries": nested}
    if shared_rules:
        document["shared_rules"] = shared_rules
    payload = json.dumps(document, ensure_ascii=False, indent=2)
    write_atomic(path, payload + "\n")


def count(violations: list[Violation]) -> Counter:
    return Counter(violation.key for violation in violations)


def compare(violations: list[Violation], base: Counter, files: set[str]) -> Comparison:
    current = count(violations)
    moved: Counter = Counter()
    for (rule, path, fingerprint), amount in base.items():
        if path not in files:
            moved[(rule, fingerprint)] += amount
    allowed: Counter = Counter()
    for key in sorted(current):
        allowed[key] = min(current[key], base.get(key, 0))
        excess = current[key] - allowed[key]
        pool = (key[0], key[2])
        taken = min(excess, moved[pool])
        moved[pool] -= taken
        allowed[key] += taken
    allowed = +allowed
    new = [violation for violation in violations if current[violation.key] > allowed.get(violation.key, 0)]
    return Comparison(new=new, allowed=allowed, loose=sum(base.values()) - sum(allowed.values()))
