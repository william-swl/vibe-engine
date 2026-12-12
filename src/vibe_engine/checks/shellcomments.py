from __future__ import annotations

import re

from ..messages import tr
from ..astgrep import Match
from ..config import Config
from ..model import Violation
from .shared import (
    COMMENT_BAN,
    DOCSTRING_BAN,
    NO_SUPPRESSION,
    SUPPRESSION_MESSAGE,
    message_for,
)

HEADER_MESSAGE = (
    "This project prohibits script header comments. Put usage in `--help`, use descriptive names and fix any underlying workaround."
)

_SUPPRESSION = re.compile(r"#\s*shellcheck\s+.*\bdisable=", re.IGNORECASE)
_DIRECTIVE = re.compile(r"#\s*shellcheck(?:\s+(?:source|source-path|shell|enable|external-sources)=\S+)+\s*", re.IGNORECASE)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=\S.*")
_CONTROL = re.compile(r"(?:if|elif|while|until|for|case)\s+\S.*;\s*(?:then|do)\b.*")
_KEYWORDS = frozenset({"fi", "done", "esac", "else", "then", "do"})
_COMMANDS = frozenset(
    {
        "echo",
        "cd",
        "rm",
        "cp",
        "mv",
        "mkdir",
        "source",
        "export",
        "eval",
        "curl",
        "unset",
        "local",
        "declare",
        "readonly",
        "sudo",
        "chmod",
        "chown",
        "kill",
        "git",
        "docker",
        "grep",
        "sed",
        "awk",
    }
)
_CODE_HINT = re.compile(r"[$\"'|><;=/-]|&&")


def is_dead_code(body: str) -> bool:
    body = body.strip()
    if body in _KEYWORDS or _ASSIGNMENT.fullmatch(body) or _CONTROL.fullmatch(body):
        return True
    word, _, rest = body.partition(" ")
    return word in _COMMANDS and bool(_CODE_HINT.search(rest))


def _own_line(lines: list[str], row: int) -> bool:
    return 0 < row <= len(lines) and lines[row - 1].lstrip().startswith("#")


def _header(found: dict[int, Match], lines: list[str]) -> set[int]:
    row = 2 if lines and lines[0].startswith("#!") else 1
    header = set()
    while row in found and _own_line(lines, row):
        header.add(row)
        row += 1
    return header


def check(rel: str, matches: list[Match], lines: list[str], config: Config) -> list[Violation]:
    allowed = [re.compile(pattern) for pattern in config.allow_comment_patterns]
    found = {match.line: match for match in matches}
    header = _header(found, lines)
    violations = []
    for row, match in sorted(found.items()):
        text = match.text
        if row == 1 and lines[0].startswith("#!") and text.startswith("#!"):
            continue
        if _SUPPRESSION.match(text):
            if config.no_suppression:
                violations.append(Violation(NO_SUPPRESSION, rel, row, tr(SUPPRESSION_MESSAGE), lines[row - 1].strip()))
            continue
        if _DIRECTIVE.fullmatch(text) or any(pattern.search(text) for pattern in allowed):
            continue
        if row in header:
            if config.docstrings == "ban":
                violations.append(Violation(DOCSTRING_BAN, rel, row, tr(HEADER_MESSAGE), lines[row - 1].strip()))
            continue
        if config.comment_ban:
            message = message_for(text.lstrip("#").strip(), is_dead_code)
            violations.append(Violation(COMMENT_BAN, rel, row, message, lines[row - 1].strip()))
    return violations
