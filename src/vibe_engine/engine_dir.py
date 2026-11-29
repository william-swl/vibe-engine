from __future__ import annotations

from pathlib import Path

from .config import BASELINE_NAME

LOCAL_FILES = ("report.html", "events.jsonl", "evidence/", "events.jsonl.lock")


def ensure_ignore(root: Path, names: tuple[str, ...] = LOCAL_FILES) -> None:
    folder = root / Path(BASELINE_NAME).parent
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / ".gitignore"
    existing = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
    missing = [name for name in names if name not in existing]
    if missing:
        target.write_text("\n".join([*existing, *missing]) + "\n", encoding="utf-8")
