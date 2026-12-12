from __future__ import annotations

from collections import Counter
from pathlib import Path

from .messages import tr
from . import baseline
from .config import BASELINE_NAME, ConfigError
from .files import git

LIMIT = 200
POINTS = 60


def _point(text: str, commit: str | None, date: str) -> dict | None:
    try:
        entries = baseline.parse(text)
    except ConfigError:
        return None
    kinds: Counter = Counter()
    for (rule, _, _), amount in entries.items():
        kinds[rule.split(":")[0]] += amount
    return {"commit": commit, "date": date, "total": sum(entries.values()), "by_kind": dict(sorted(kinds.items()))}


def _sample(items: list, points: int) -> list:
    if points <= 0:
        return []
    if points == 1:
        return items[-1:]
    if len(items) <= points:
        return items
    step = (len(items) - 1) / (points - 1)
    return [items[round(index * step)] for index in range(points)]


def history(root: Path, now: str, limit: int = LIMIT, points: int = POINTS, *, working_root: Path | None = None) -> dict:
    working = (working_root or root) / BASELINE_NAME
    current = _point(working.read_text(encoding="utf-8"), None, now) if working.is_file() else None
    listed = git(root, "log", "--format=%H%x09%cI", f"--max-count={limit}", "--", BASELINE_NAME)
    if listed.returncode != 0:
        return {"available": False, "reason": tr("No baseline history outside Git."), "points": []}
    commits = [line.split("\t") for line in listed.stdout.splitlines() if "\t" in line]
    found = []
    for sha, date in _sample(list(reversed(commits)), points):
        shown = git(root, "show", f"{sha}:./{BASELINE_NAME}")
        point = _point(shown.stdout, sha[:10], date) if shown.returncode == 0 else None
        if point:
            found.append(point)
    if current:
        found.append(current)
    if not found:
        return {"available": False, "reason": tr("No baseline history yet."), "points": []}
    return {"available": True, "reason": "", "points": found}
