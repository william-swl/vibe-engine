from __future__ import annotations

import argparse
import difflib
from pathlib import Path

from vibe_engine.cli import build_parser


def rows(parser: argparse.ArgumentParser) -> list[str]:
    children = [child for action in parser._actions if isinstance(action, argparse._SubParsersAction)
                for child in action.choices.values()]
    options = sorted(flag for action in parser._actions for flag in action.option_strings if flag.startswith("--") and flag != "--help")
    current = [f"| `{parser.prog}` | {' '.join(f'`{flag}`' for flag in options) or '—'} |"] if options or not children else []
    return current + [line for child in children for line in rows(child)]


def main() -> int:
    reference = Path("docs-site/reference/commands.md").read_text(encoding="utf-8")
    section = reference.partition("## 命令与选项速查\n")[2].partition("\n## ")[0]
    actual = [line for line in section.splitlines() if line.startswith("| `vibe-engine")]
    expected = sorted(rows(build_parser()))
    if actual == expected:
        return 0
    print("\n".join(difflib.unified_diff(actual, expected, "commands.md", "build_parser()", lineterm="")))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
