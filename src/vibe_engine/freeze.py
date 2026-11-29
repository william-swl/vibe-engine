from __future__ import annotations

from datetime import date

from .config import Config, Frozen, advice, under
from .evidence import glob_match
from .model import Violation


def today() -> date:
    return date.today()


def active(config: Config) -> tuple[Frozen, ...]:
    now = today()
    return tuple(rule for rule in config.frozen if rule.active(now))


def _wildcard(pattern: str) -> bool:
    return "*" in pattern or "?" in pattern


def covers(pattern: str, previous: str) -> bool:
    if _wildcard(pattern) or _wildcard(previous):
        return pattern == previous
    return under(previous, pattern)


def _matches(path: str, pattern: str) -> bool:
    return glob_match(path, pattern) if _wildcard(pattern) else under(path, pattern)


def violations(paths: set[str], *configs: Config) -> list[Violation]:
    rules = {prefix: rule for config in configs for rule in active(config) for prefix in rule.paths}
    found = []
    for path in sorted(paths):
        matches = [prefix for prefix in rules if _matches(path, prefix)]
        if matches:
            prefix = max(matches, key=len)
            rule = rules[prefix]
            found.append(Violation(f"frozen:{prefix}", path, 1, advice(rule.why, rule.instead), path))
    return found
