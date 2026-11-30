from __future__ import annotations

import ast
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from .checks.boundaries import targets
from .config import IMPORT_CYCLE, Config, ConfigError, under
from .jsresolve import EXTENSIONS, Resolver, crosses, inside
from .model import Violation
from .modules import matches, module_name

if TYPE_CHECKING:
    from .config import Boundary

MAX_NODES = 80


@dataclass(frozen=True, order=True)
class Edge:
    source: str
    target: str
    line: int
    type_only: bool
    boundary: bool


def _type_guard(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "TYPE_CHECKING"
    return isinstance(node, ast.Attribute) and node.attr == "TYPE_CHECKING" and isinstance(node.value, ast.Name) and node.value.id in {"typing", "typing_extensions"}


def _forbidden(boundaries: tuple[Boundary, ...], source: str, target: str) -> bool:
    return any(matches(source, rule.source) and any(matches(target, prefix) for prefix in rule.forbidden) for rule in boundaries)


class ImportGraph:
    def __init__(self, config: Config, discovered: dict[str, list[str]]) -> None:
        self.config = config
        self.python_modules: dict[str, str] = {}
        for path in sorted(discovered.get("python", []), key=lambda path: (not path.endswith("/__init__.py"), path)):
            name, _ = module_name(path, config.source_roots)
            if name:
                self.python_modules.setdefault(name, path)
        self.js_files = set(discovered.get("js", []))
        self.js_resolver = Resolver(config) if self.js_files else None
        self.python_boundaries = config.boundaries_for("python")
        self.js_boundaries = config.boundaries_for("js")
        self.nodes = set(discovered.get("python", [])) | self.js_files
        self.edges: set[Edge] = set()

    def add_python(self, path: str, tree: ast.AST, module: str, package: str) -> None:
        nodes = list(ast.walk(tree))
        type_nodes = {child for node in nodes if isinstance(node, ast.If) and _type_guard(node.test) for statement in node.body for child in ast.walk(statement)}
        for node in nodes:
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            names = targets(node, package)
            for name in names:
                target = self.python_modules.get(name)
                if target is None and isinstance(node, ast.Import):
                    parent = name
                    while parent and target is None:
                        parent = parent.rpartition(".")[0]
                        target = self.python_modules.get(parent)
                if target is None or (target == path and (isinstance(node, ast.ImportFrom) or name != module)):
                    continue
                self.edges.add(Edge(path, target, node.lineno, node in type_nodes, _forbidden(self.python_boundaries, module, name)))

    def add_js(self, path: str, line: int, spec: str, type_only: bool) -> None:
        resolver = self.js_resolver
        if resolver is None:
            return
        candidates = resolver.graph_targets(spec, path)
        target = next((candidate + suffix for candidate in candidates for suffix in EXTENSIONS if candidate + suffix in self.js_files), None)
        if target is None:
            for candidate in candidates:
                stem = PurePosixPath(candidate).suffix
                if stem in {".js", ".jsx", ".mjs", ".cjs"}:
                    suffixes = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",)}[stem]
                    target = next((candidate[:-len(stem)] + suffix for suffix in suffixes if candidate[:-len(stem)] + suffix in self.js_files), None)
                    if target is not None:
                        break
        if target is not None:
            boundary = any(inside(resolver, path, rule.source) and any(crosses(resolver, spec, path, prefix) for prefix in rule.forbidden) for rule in self.js_boundaries)
            self.edges.add(Edge(path, target, line, type_only, boundary))

    def cycles(self) -> dict[Edge, tuple[str, ...]]:
        forward: dict[str, set[str]] = {node: set() for node in self.nodes}
        reverse: dict[str, set[str]] = {node: set() for node in self.nodes}
        for edge in self.edges:
            if not edge.type_only:
                forward[edge.source].add(edge.target)
                reverse[edge.target].add(edge.source)
        adjacency = {node: sorted(neighbors) for node, neighbors in forward.items()}
        components = _components(adjacency, reverse)
        found = {}
        for edge in sorted(self.edges):
            if edge.type_only or components[edge.source] != components[edge.target]:
                continue
            circuit = [edge.source, *_return_path(edge.target, edge.source, adjacency, components)]
            circuit.pop()
            pivot = circuit.index(min(circuit))
            found[edge] = tuple(circuit[pivot:] + circuit[:pivot])
        return found

    def violations(self) -> list[Violation]:
        return [Violation(IMPORT_CYCLE, edge.source, edge.line, "循环依赖：" + " → ".join((*cycle, cycle[0])), " → ".join((*cycle, cycle[0]))) for edge, cycle in self.cycles().items()]

    def mermaid(self, depth: int, focus: str | None) -> str:
        def group(path: str) -> str:
            parts = path.split("/")
            for root in self.config.source_roots:
                prefix = root.strip("/")
                if prefix in ("", "."):
                    break
                if path != prefix and under(path, prefix):
                    return "/".join(parts[:len(prefix.split("/")) + depth])
            return "/".join(parts[:depth])

        nodes = self.nodes
        edges = self.edges
        if focus:
            prefix = focus.removeprefix("./").rstrip("/")
            module_prefix = prefix.replace("/", ".")
            selected = {node for node in nodes if node == prefix or node.startswith(prefix + "/") or group(node) == prefix}
            selected.update(path for name, path in self.python_modules.items() if matches(name, module_prefix))
            if not selected:
                raise ConfigError(f"导入图中找不到 {focus}")
            edges = {edge for edge in edges if edge.source in selected or edge.target in selected}
            nodes = selected | {path for edge in edges for path in (edge.source, edge.target)}
        grouped = sorted({group(node) for node in nodes})
        if len(grouped) > MAX_NODES:
            raise ConfigError(f"导入图有 {len(grouped)} 个节点。请调低 --depth 或用 --focus 缩小范围。")
        ids = {node: f"n{index}" for index, node in enumerate(grouped)}
        rows = ["flowchart LR", *(f'    {ids[node]}["{_label(node)}"]' for node in grouped)]
        rows.extend(_mermaid_links(edges, self.cycles(), group, ids))
        return "\n".join(rows)


def _mermaid_links(
    edges: set[Edge], cycles: dict[Edge, tuple[str, ...]], group: Callable[[str], str], ids: dict[str, str],
) -> Iterator[str]:
    links: dict[tuple[str, str], set[str]] = {}
    runtime = set()
    for edge in edges:
        pair = (group(edge.source), group(edge.target))
        if pair[0] == pair[1] and edge not in cycles and not edge.boundary:
            continue
        flags = links.setdefault(pair, set())
        if edge.boundary:
            flags.add("违反边界")
        if edge in cycles:
            flags.add("循环")
        if not edge.type_only:
            runtime.add(pair)
    for pair, flags in sorted(links.items()):
        if pair not in runtime:
            flags.add("仅类型")
        arrow = "==>" if "循环" in flags else "-.->" if flags else "-->"
        label = "|" + "、".join(sorted(flags)) + "|" if flags else ""
        yield f"    {ids[pair[0]]} {arrow}{label} {ids[pair[1]]}"


def _label(text: str) -> str:
    return "".join(char if char.isalnum() or char in "_./-@ " else f"#{ord(char)};" for char in text)


def _finish_order(forward: dict[str, list[str]]) -> list[str]:
    visited = set()
    ordered = []
    for root in sorted(forward):
        if root in visited:
            continue
        visited.add(root)
        stack: list[tuple[str, Iterator[str]]] = [(root, iter(forward[root]))]
        while stack:
            node, children = stack[-1]
            child = next(children, None)
            if child is None:
                ordered.append(node)
                stack.pop()
            elif child not in visited:
                visited.add(child)
                stack.append((child, iter(forward[child])))
    return ordered


def _components(forward: dict[str, list[str]], reverse: dict[str, set[str]]) -> dict[str, str]:
    assigned = {}
    for root in reversed(_finish_order(forward)):
        if root in assigned:
            continue
        pending = [root]
        assigned[root] = root
        while pending:
            for node in reverse[pending.pop()]:
                if node not in assigned:
                    assigned[node] = root
                    pending.append(node)
    return assigned


def _return_path(start: str, end: str, adjacency: dict[str, list[str]], components: dict[str, str]) -> list[str]:
    seen: dict[str, str | None] = {start: None}
    queue = deque([start])
    while end not in seen:
        current = queue.popleft()
        for child in adjacency[current]:
            if child not in seen and components[child] == components[end]:
                seen[child] = current
                queue.append(child)
    node: str | None = end
    path = []
    while node is not None:
        path.append(node)
        node = seen[node]
    return path[::-1]
