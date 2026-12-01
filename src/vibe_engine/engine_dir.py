from __future__ import annotations

from pathlib import Path

from .config import BASELINE_NAME
from .files import git

LOCAL_FILES = ("report.html", "events.jsonl", "evidence/", "events.jsonl.lock")


def managed_admin(root: Path) -> Path | None:
    if not (root / ".git").is_file():
        return None
    located = git(root, "rev-parse", "--show-toplevel", "--absolute-git-dir")
    lines = located.stdout.splitlines()
    if located.returncode or len(lines) != 2 or Path(lines[0]).resolve() != root.resolve():
        return None
    admin = Path(lines[1])
    marker = admin / "vibe-engine-task-id"
    return admin if marker.is_file() and not marker.is_symlink() else None


def ensure_ignore(root: Path, names: tuple[str, ...] = LOCAL_FILES) -> None:
    folder = root / Path(BASELINE_NAME).parent
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / ".gitignore"
    existing = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
    missing = [name for name in names if name not in existing]
    if missing:
        target.write_text("\n".join([*existing, *missing]) + "\n", encoding="utf-8")
