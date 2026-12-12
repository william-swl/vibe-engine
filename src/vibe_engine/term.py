from __future__ import annotations

import os
import sys

from wcwidth import wcswidth

CODES = {
    "bold": "1",
    "dim": "2",
    "red": "31",
    "green": "32",
    "yellow": "33",
    "cyan": "36",
}


def use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def style(text: str, role: str, *, color: bool | None = None) -> str:
    enabled = use_color() if color is None else color
    if not enabled or role not in CODES:
        return text
    return f"\x1b[{CODES[role]}m{text}\x1b[0m"


def display_width(text: str) -> int:
    width = wcswidth(text)
    return len(text) if width < 0 else width


def ljust(text: str, width: int) -> str:
    pad = max(0, width - display_width(text))
    return text + " " * pad
