from __future__ import annotations

import ast

from ..messages import tr
from ..config import Config
from ..model import Violation
from .shared import COMMENT_BAN, DOCSTRING_BAN

BARE_STRING_MESSAGE = (
    "Remove bare strings. Express constraints with tests, `vibe-engine rule ban` or `vibe-engine rule boundary`."
)
PRIVATE_DOCSTRING_MESSAGE = (
    "Only modules, public classes and public functions allow docstrings. Use names and types elsewhere and fix any underlying workaround."
)
ANY_DOCSTRING_MESSAGE = "This project prohibits docstrings. Express usage with names and types and fix any underlying workaround."

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_DEFINITIONS = (*_FUNCTIONS, ast.ClassDef)
_BLOCKS = (ast.stmt, ast.ExceptHandler, getattr(ast, "match_case", ast.stmt))


def _is_text(node: ast.AST) -> bool:
    if not isinstance(node, ast.Expr):
        return False
    value = node.value
    return isinstance(value, ast.JoinedStr) or (isinstance(value, ast.Constant) and isinstance(value.value, str))


def _docstring(node: ast.AST) -> ast.Expr | None:
    if not isinstance(node, (ast.Module, *_DEFINITIONS)) or not node.body:
        return None
    first = node.body[0]
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        return first
    return None


def _is_public(node: ast.AST, hidden: bool) -> bool:
    if isinstance(node, ast.Module):
        return True
    if hidden or not isinstance(node, _DEFINITIONS):
        return False
    name = node.name
    return not name.startswith("_") or (name.startswith("__") and name.endswith("__"))


def _scan(node: ast.AST, hidden: bool, config: Config, found: list[tuple[int, str, str]]) -> None:
    docstring = _docstring(node)
    if docstring is not None:
        if config.docstrings == "ban":
            found.append((docstring.lineno, DOCSTRING_BAN, tr(ANY_DOCSTRING_MESSAGE)))
        elif config.docstrings == "public" and not _is_public(node, hidden):
            found.append((docstring.lineno, DOCSTRING_BAN, tr(PRIVATE_DOCSTRING_MESSAGE)))
    inner_hidden = hidden or isinstance(node, _FUNCTIONS)
    if isinstance(node, ast.ClassDef) and not _is_public(node, hidden):
        inner_hidden = True
    for child in ast.iter_child_nodes(node):
        if child is docstring or not isinstance(child, _BLOCKS):
            continue
        if _is_text(child):
            if config.comment_ban:
                found.append((child.lineno, COMMENT_BAN, tr(BARE_STRING_MESSAGE)))
            continue
        _scan(child, inner_hidden, config, found)


def check(rel: str, tree: ast.AST, lines: list[str], config: Config) -> list[Violation]:
    if not config.comment_ban and config.docstrings == "allow":
        return []
    found: list[tuple[int, str, str]] = []
    _scan(tree, False, config, found)
    return [Violation(rule, rel, row, message, lines[row - 1].strip()) for row, rule, message in sorted(found)]
