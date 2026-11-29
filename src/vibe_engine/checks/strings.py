from __future__ import annotations

import ast

from ..config import Config
from ..model import Violation
from .shared import COMMENT_BAN, DOCSTRING_BAN

BARE_STRING_MESSAGE = (
    "裸字符串等同于注释，同样禁止：删掉它。它想表达的约束写成测试，"
    "或用 `vibe-engine rule ban` / `vibe-engine rule boundary` 写成规则。"
)
PRIVATE_DOCSTRING_MESSAGE = (
    "docstring 只允许写在模块、公开类和公开函数上，用来说明接口怎么用。"
    "私有或嵌套定义的意图用命名和类型表达；它若在辩解一个绕路的做法，先把那个做法改对。"
)
ANY_DOCSTRING_MESSAGE = "本仓禁止 docstring：接口的用法用命名和类型表达；它若在辩解一个绕路的做法，先把那个做法改对。"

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
            found.append((docstring.lineno, DOCSTRING_BAN, ANY_DOCSTRING_MESSAGE))
        elif config.docstrings == "public" and not _is_public(node, hidden):
            found.append((docstring.lineno, DOCSTRING_BAN, PRIVATE_DOCSTRING_MESSAGE))
    inner_hidden = hidden or isinstance(node, _FUNCTIONS)
    if isinstance(node, ast.ClassDef) and not _is_public(node, hidden):
        inner_hidden = True
    for child in ast.iter_child_nodes(node):
        if child is docstring or not isinstance(child, _BLOCKS):
            continue
        if _is_text(child):
            if config.comment_ban:
                found.append((child.lineno, COMMENT_BAN, BARE_STRING_MESSAGE))
            continue
        _scan(child, inner_hidden, config, found)


def check(rel: str, tree: ast.AST, lines: list[str], config: Config) -> list[Violation]:
    if not config.comment_ban and config.docstrings == "allow":
        return []
    found: list[tuple[int, str, str]] = []
    _scan(tree, False, config, found)
    return [Violation(rule, rel, row, message, lines[row - 1].strip()) for row, rule, message in sorted(found)]
