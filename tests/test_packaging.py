from __future__ import annotations

import re
from pathlib import Path

from vibe_engine import term
from vibe_engine.config import tomllib

ROOT = Path(__file__).resolve().parent.parent


def test_runtime_dependencies_declare_terminal_width_support() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = {re.split(r"[<>=!~\[; ]", item, maxsplit=1)[0].lower() for item in data["project"]["dependencies"]}
    assert "wcwidth" in names


def test_display_width_counts_wide_and_combining_characters() -> None:
    assert term.display_width("abc") == 3
    assert term.display_width("中文") == 4
    assert term.display_width("a中b") == 4
    assert term.display_width("🙂") == 2
    assert term.display_width("e\u0301") == 1
    assert term.display_width("\u200b") == 0


def test_ljust_pads_to_display_width() -> None:
    assert term.ljust("中文", 8) == "中文    "
    assert term.ljust("a中b", 6) == "a中b  "
    assert term.ljust("abc", 2) == "abc"
