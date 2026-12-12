from __future__ import annotations

import ast
import codecs
import io
import re
import tokenize

from ..config import Config
from ..model import Violation
from ..messages import tr
from .shared import (
    COMMENT_BAN,
    DEAD_CODE_MESSAGE,
    EXPLANATION_MESSAGE,
    MARKER_MESSAGE,
    NO_SUPPRESSION,
    SUPPRESSION_MESSAGE,
    message_for,
)

__all__ = [
    "COMMENT_BAN",
    "DEAD_CODE_MESSAGE",
    "EXPLANATION_MESSAGE",
    "MARKER_MESSAGE",
    "NO_SUPPRESSION",
    "SUPPRESSION_MESSAGE",
    "check",
    "comment_message",
]

_SUPPRESSION = re.compile(
    r"#\s*(noqa\b|type:\s*ignore|pyright:\s*ignore|mypy:\s*ignore(?![\w-])|(?:ruff|flake8):\s*noqa|pylint:\s*disable|pragma:\s*no\s*cover|nosec\b)",
    re.IGNORECASE,
)
_TYPE_SUPPRESSION = re.compile(
    r"#\s*(?:mypy:\s*.*?\bdisable[-_]error[-_]code\s*="
    r"|mypy:\s*(?:(?:[^,\"]|\"[^\"]*\")*,\s*)*ignore[-_]errors(?:\s*=\s*(?:true|yes|on|1))?(?=\s*(?:,|$))"
    r"|pyright:\s*.*?\breport\w+\s*=\s*(?:false|none)\b)",
    re.IGNORECASE,
)
_DIRECTIVE = re.compile(
    r"#\s*(?:"
    r"fmt:\s*(?:off|on|skip)"
    r"|isort:\s*(?:skip|skip_file|off|on|split)"
    r"|ruff:\s*isort:\s*(?:skip|skip_file|off|on|split)"
    r"|yapf:\s*(?:disable|enable)"
    r"|pragma:\s*(?:no branch|no mutate|allowlist secret)"
    r"|pylint:\s*enable=[\w-]+(?:\s*,\s*[\w-]+)*"
    r"|pyright:\s*(?:basic|standard|strict|\w+=\w+(?:\s*,\s*\w+=\w+)*)"
    r"|mypy:\s*[\w-]+(?:=(?:\"[^\"]*\"|[^\s,]+))?(?:\s*,\s*[\w-]+(?:=(?:\"[^\"]*\"|[^\s,]+))?)*"
    r")\s*",
    re.IGNORECASE,
)
_FUNCTIONAL = re.compile(r"#\s*%%(?:\s.*)?|#\s*(?:end)?region\b.*|#:.*", re.IGNORECASE)
_TYPE_COMMENT = re.compile(r"#\s*type:\s*(.+)")
_ENCODING = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", re.ASCII)
_NOT_CODE = (ast.Global, ast.Nonlocal)


def _encoding_row(lines: list[str]) -> int | None:
    for row, line in enumerate(lines[:2], 1):
        cookie = _ENCODING.match(line)
        if cookie:
            try:
                codecs.lookup(cookie.group(1))
            except LookupError:
                return None
            return row
        content = line.strip(" \t\f\r")
        if content and not content.startswith("#"):
            break
    return None


def _parses(text: str, mode: str) -> bool:
    try:
        ast.parse(text, mode=mode)
    except (SyntaxError, ValueError):
        return False
    return True


def _is_type_comment(comment: str) -> bool:
    found = _TYPE_COMMENT.fullmatch(comment)
    if not found:
        return False
    annotation = found.group(1).strip()
    if not (_parses(annotation, "eval") or _parses(annotation, "func_type")):
        return False
    return all(token.type != tokenize.COMMENT for token in tokenize.generate_tokens(io.StringIO(annotation).readline))


def _is_directive(comment: str) -> bool:
    return bool(_DIRECTIVE.fullmatch(comment)) or _is_type_comment(comment)


def _is_dead_code(body: str) -> bool:
    try:
        statements = ast.parse(body).body
    except (SyntaxError, ValueError):
        return False
    if len(statements) != 1:
        return False
    statement = statements[0]
    if isinstance(statement, _NOT_CODE):
        return False
    if isinstance(statement, ast.AnnAssign):
        return statement.value is not None
    if isinstance(statement, ast.Expr):
        return isinstance(statement.value, ast.Call)
    return True


def comment_message(comment: str) -> str:
    return message_for(comment.lstrip("#").strip(), _is_dead_code)


def _classify(comment: str, header: bool, allowed: list) -> str | None:
    if _SUPPRESSION.search(comment) or _TYPE_SUPPRESSION.search(comment):
        return NO_SUPPRESSION
    if header:
        return None
    if _FUNCTIONAL.fullmatch(comment) or _is_directive(comment) or any(pattern.search(comment) for pattern in allowed):
        return None
    return COMMENT_BAN


def check(rel: str, text: str, lines: list[str], config: Config) -> list[Violation]:
    enabled = {COMMENT_BAN: config.comment_ban, NO_SUPPRESSION: config.no_suppression}
    if not any(enabled.values()):
        return []
    allowed = [re.compile(pattern) for pattern in config.allow_comment_patterns]
    encoding_row = _encoding_row(lines)
    found = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type != tokenize.COMMENT:
                continue
            row = token.start[0]
            header = row == encoding_row or (token.start == (1, 0) and token.string.startswith("#!"))
            rule = _classify(token.string, header, allowed)
            if not rule or not enabled[rule]:
                continue
            message = tr(SUPPRESSION_MESSAGE) if rule == NO_SUPPRESSION else comment_message(token.string)
            found.append(Violation(rule, rel, row, message, lines[row - 1].strip()))
    except (tokenize.TokenError, SyntaxError):
        return found
    return found
