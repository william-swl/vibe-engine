from __future__ import annotations

import ast
import os
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .architecture import ImportGraph
from .config import Config
from .files import python_inputs
from .modules import module_name

DOC_SUFFIXES = {".md", ".rst"}
PYTEST_CONFIGS = ("pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "pyproject.toml", "tox.ini", "setup.cfg")


@dataclass
class SelectionPlan:
    affected: list[list[str]]
    always: list[str]
    known: list[str]


def suite_inputs(config: Config, touched: set[str], run: str) -> bool:
    if any(Path(path).suffix.lower() not in DOC_SUFFIXES for path in touched):
        return True
    if "doctest" in run or "doctest" in os.environ.get("PYTEST_ADDOPTS", ""):
        return True
    try:
        return any("doctest" in path.read_text(encoding="utf-8") for name in PYTEST_CONFIGS if (path := config.root / name).is_file())
    except (OSError, UnicodeError):
        return True


def _dependents(reverse: dict[str, set[str]], path: str) -> set[str]:
    seen = {path}
    pending = [path]
    while pending:
        new = reverse.get(pending.pop(), set()) - seen
        seen.update(new)
        pending.extend(new)
    return seen


def _opaque(tree: ast.AST, local_names: set[str]) -> bool:
    return any(
        isinstance(node, ast.Name) and node.id in {"__import__", "pytest_plugins"}
        or isinstance(node, ast.Attribute) and node.attr in {"import_module", "load_module", "exec_module", "run_module", "run_path"}
        or isinstance(node, ast.ImportFrom) and node.module in {"importlib", "runpy"}
        or isinstance(node, ast.Import) and any(alias.name == "subprocess" for alias in node.names)
        or isinstance(node, ast.ImportFrom) and node.module == "subprocess"
        or isinstance(node, ast.Import) and any(alias.name.split(".")[0] in local_names for alias in node.names)
        or isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] in local_names
        for node in ast.walk(tree)
    )


def _reverse_imports(config: Config, paths: list[str]) -> tuple[dict[str, set[str]], set[str]] | None:
    graph = ImportGraph(config, {"python": paths})
    if len(graph.python_modules) != len(paths):
        return None
    local_names = {part for name in graph.python_modules for part in name.split(".")[1:]} - {
        name.split(".")[0] for name in graph.python_modules
    }
    opaque: set[str] = set()
    try:
        for path in paths:
            tree = ast.parse((config.root / path).read_bytes(), filename=path)
            if _opaque(tree, local_names):
                opaque.add(path)
            graph.add_python(path, tree, *module_name(path, config.source_roots))
    except (OSError, SyntaxError, ValueError):
        return None
    reverse: dict[str, set[str]] = defaultdict(set)
    for edge in graph.edges:
        reverse[edge.target].add(edge.source)
    for path in paths:
        for parent in Path(path).parents:
            init = (parent / "__init__.py").as_posix()
            if init in graph.nodes:
                reverse[init].add(path)
    return reverse, opaque


def _test_module(path: str) -> bool:
    name = Path(path).name
    return (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")


def _scoped_tests(config: Config, touched: set[str], fallback: tuple[str, ...]) -> SelectionPlan | None:
    tests = {path for path in touched if _test_module(path)}
    paths = python_inputs(config, (".py",))
    if not set(fallback).issubset(paths):
        return None
    uncertain = SelectionPlan([], paths, paths) if tests else None
    if any(Path(path).name in {*PYTEST_CONFIGS, "conftest.py", "__init__.py", "setup.py", "sitecustomize.py"} for path in touched):
        return uncertain
    sources = (touched - tests).intersection(paths)
    if not tests and not sources:
        return None
    imports = _reverse_imports(config, paths)
    if imports is None or not tests.issubset(paths):
        return uncertain
    reverse, opaque = imports
    groups = [_dependents(reverse, path) for path in sorted(tests)]
    additional: set[str] = set().union(*(_dependents(reverse, path) for path in sources))
    if any(Path(path).name == "conftest.py" for group in [*groups, additional] for path in group):
        return uncertain
    if any(Path(path).name == "conftest.py" for path in opaque):
        stems = {Path(path).stem for path in sources}
        filenames = {name for stem in stems for name in (f"test_{stem}.py", f"{stem}_test.py")}
        additional = {path for path in additional if Path(path).name in filenames}
    if not tests and not any(_test_module(path) for path in additional):
        return None
    always = sorted(additional.union(fallback)) if touched != tests else []
    return SelectionPlan([sorted(group) for group in groups], always, paths)


def impact(config: Config, touched: set[str], fallback: tuple[str, ...] = ()) -> SelectionPlan | None:
    if fallback:
        return _scoped_tests(config, touched, fallback)
    if not touched or any(Path(path).suffix != ".py" or Path(path).name in {"__init__.py", "conftest.py", "setup.py", "sitecustomize.py"} for path in touched):
        return None
    paths = python_inputs(config, (".py",))
    if not touched.issubset(paths):
        return None
    imports = _reverse_imports(config, paths)
    if imports is None:
        return None
    reverse, opaque = imports
    groups = [_dependents(reverse, path) for path in sorted(touched)]
    unknown = set().union(*(_dependents(reverse, path) for path in opaque))
    if any(Path(path).name == "conftest.py" for group in [*groups, unknown] for path in group):
        return None
    return SelectionPlan([sorted(group) for group in groups], sorted(unknown), paths)
