from __future__ import annotations

import re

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

PRIVATE_DOCSTRING_MESSAGE = (
    "JSDoc 只允许写在导出声明上，用来说明接口怎么用。其余定义的意图用命名和类型表达；"
    "它若在辩解一个绕路的做法，先把那个做法改对。"
)
ANY_DOCSTRING_MESSAGE = "本仓禁止 JSDoc：接口的用法用命名和类型表达；它若在辩解一个绕路的做法，先把那个做法改对。"

_SUPPRESSION = re.compile(
    r"@ts-(?:ignore|expect-error|nocheck)|eslint-disable|biome-ignore|oxlint-disable|(?:istanbul|c8|v8)\s+ignore|tslint:disable",
    re.IGNORECASE,
)
_DIRECTIVES = [
    re.compile(pattern, re.DOTALL)
    for pattern in (
        r"///\s*<(?:reference|amd-module|amd-dependency)\b[^>]*/>\s*",
        r"//\s*@ts-check\s*",
        r"/\*{1,2}\s*@jsx(?:Runtime|ImportSource|Frag)?\s+\S+\s*\*/",
        r"/\*\s*eslint-env\s+[\w\s,-]+\*/",
        r"/\*\s*globals?\s+[\w$\s,:-]+\*/",
        r"(?://|/\*{1,2})\s*@(?:jest|vitest)-environment\s+\S+\s*(?:\*/)?",
        r"(?://|/\*)\s*prettier-ignore\s*(?:\*/)?",
        r"/\*\s*(?:webpack[A-Za-z]+\s*:|@vite-ignore|#__PURE__|@__PURE__|@__NO_SIDE_EFFECTS__|@__INLINE__)[^*]*\*/",
        r"//\s*#?(?:end)?region\b.*",
    )
]
_KEYWORDS = frozenset(
    {"const", "let", "var", "import", "export", "return", "throw", "await", "if", "for", "while", "function", "class"}
)
_CODE_HINT = re.compile(r"[=(){};]")
_CALL = re.compile(r"[\w.$]+\([^)]*\);?")
_LEADING_STAR = re.compile(r"^\s*\*+\s?", re.MULTILINE)


def comment_body(text: str) -> str:
    body = text.strip()
    if body.startswith("//"):
        body = body.lstrip("/")
    elif body.startswith("/*"):
        body = body[2:]
        body = body.removesuffix("*/")
        body = _LEADING_STAR.sub("", body)
    return " ".join(body.split())


def is_dead_code(body: str) -> bool:
    body = body.strip()
    if _CALL.fullmatch(body) or body.endswith(";"):
        return True
    word, _, rest = body.partition(" ")
    return word in _KEYWORDS and bool(_CODE_HINT.search(rest))


def _directive(text: str) -> bool:
    return any(pattern.fullmatch(text.strip()) for pattern in _DIRECTIVES)


_CAST = re.compile(r"/\*\*\s*@(?:type|satisfies|as)\s*\{.*\}\s*\*/", re.DOTALL)


def _is_cast(match: Match, lines: list[str]) -> bool:
    if "\n" in match.text or not _CAST.fullmatch(match.text):
        return False
    return lines[match.line - 1][match.column + len(match.text) :].lstrip().startswith("(")


def _docstring_like(match: Match, lines: list[str]) -> bool:
    if match.text == "/**/" or not match.text.startswith("/**") or lines[match.line - 1][: match.column].strip():
        return False
    following = match.line + match.text.count("\n")
    if following >= len(lines):
        return False
    next_line = lines[following].strip()
    return bool(next_line) and not next_line.startswith(("//", "/*"))


def check(rel: str, matches: list[Match], exported: set[int], lines: list[str], config: Config) -> list[Violation]:
    allowed = [re.compile(pattern) for pattern in config.allow_comment_patterns]
    violations = []
    for match in sorted(matches, key=lambda item: (item.line, item.column)):
        row, text = match.line, match.text
        fingerprint = lines[row - 1].strip()
        if _SUPPRESSION.search(text):
            if config.no_suppression:
                violations.append(Violation(NO_SUPPRESSION, rel, row, SUPPRESSION_MESSAGE, fingerprint))
            continue
        if _directive(text) or _is_cast(match, lines) or any(pattern.search(text) for pattern in allowed):
            continue
        if _docstring_like(match, lines):
            if config.docstrings == "allow" or (config.docstrings == "public" and row in exported):
                continue
            message = ANY_DOCSTRING_MESSAGE if config.docstrings == "ban" else PRIVATE_DOCSTRING_MESSAGE
            violations.append(Violation(DOCSTRING_BAN, rel, row, message, fingerprint))
            continue
        if config.comment_ban:
            violations.append(Violation(COMMENT_BAN, rel, row, message_for(comment_body(text), is_dead_code), fingerprint))
    return violations
