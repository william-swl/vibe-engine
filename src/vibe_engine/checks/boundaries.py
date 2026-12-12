from __future__ import annotations

import ast

from ..messages import tr
from ..config import Boundary
from ..model import Violation
from ..modules import matches, resolve_relative


def targets(node: ast.AST, package: str) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        base = resolve_relative(package, node.level, node.module)
        names = [f"{base}.{alias.name}" if base else alias.name for alias in node.names if alias.name != "*"]
        return [base, *names] if base else names
    return []


def check(
    rel: str,
    tree: ast.AST,
    lines: list[str],
    module: str,
    package: str,
    boundaries: tuple[Boundary, ...],
) -> list[Violation]:
    applicable = [item for item in boundaries if matches(module, item.source)]
    if not applicable:
        return []
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        imported = targets(node, package)
        if not imported:
            continue
        for item in applicable:
            crossed = next(
                (target for target in item.forbidden if any(matches(name, target) for name in imported)),
                None,
            )
            if crossed:
                found.append(
                    Violation(
                        f"boundary:{item.source}",
                        rel,
                        node.lineno,
                        tr("{0} ({1} must not depend on {2})").format(item.message, item.source, crossed),
                        lines[node.lineno - 1].strip(),
                    )
                )
    return found
