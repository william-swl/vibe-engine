from __future__ import annotations

import ast
import builtins
import symtable
from collections import defaultdict
from collections.abc import Iterator

from ..config import BannedApi
from ..model import Violation
from ..modules import matches, resolve_relative

_COMPREHENSIONS = {ast.ListComp: "listcomp", ast.SetComp: "setcomp", ast.DictComp: "dictcomp", ast.GeneratorExp: "genexpr"}
_TRANSPARENT = ("function", "class")


def _kind(name: str) -> str:
    return name.strip("<>")


def _flatten(table: symtable.SymbolTable) -> list[symtable.SymbolTable]:
    found = []
    for child in table.get_children():
        if child.get_type() in _TRANSPARENT:
            found.append(child)
        else:
            found.extend(_flatten(child))
    return found


class _Scope:
    def __init__(self, table: symtable.SymbolTable | None, kind: str) -> None:
        self.table = table
        self.kind = kind
        self.comprehension_targets: set[str] = set()
        self.inlined = False
        self.aliases: dict[str, str] = {}
        self.star: dict[str, str] = {}
        self.later_aliases: dict[str, str] = {}
        self.later_star: dict[str, str] = {}
        self.pending: dict[tuple[str, int], list[symtable.SymbolTable]] = defaultdict(list)
        for child in _flatten(table) if table is not None else ():
            label = child.get_type() + ":" + child.get_name() if child.get_type() == "class" else _kind(child.get_name())
            if child.get_type() == "function" and label != "lambda" and ".0" not in child.get_identifiers():
                label = "function:" + label
            self.pending[(label, child.get_lineno())].append(child)

    def take(self, label: str, line: int) -> symtable.SymbolTable | None:
        found = self.pending.get((label, line))
        return found.pop(0) if found else None

    def binding(self, name: str, module_level: bool) -> str | None:
        if name in self.comprehension_targets:
            return "shadow"
        table = self.table
        if table is None or name not in table.get_identifiers():
            return None
        symbol = table.lookup(name)
        if symbol.is_declared_global() and symbol.is_imported() and name in self.aliases:
            return "import"
        if module_level:
            bound = symbol.is_local() or symbol.is_imported()
        else:
            bound = (symbol.is_local() or symbol.is_parameter() or symbol.is_imported()) and not symbol.is_global()
        if not bound:
            return None
        return "import" if symbol.is_imported() else "shadow"


class _Scanner(ast.NodeVisitor):
    def __init__(self, package: str, apis: list[str], source: str, filename: str) -> None:
        self.package = package
        self.apis = apis
        self.hits: dict[tuple[int, int, str], None] = {}
        try:
            root = symtable.symtable(source, filename, "exec")
        except (SyntaxError, ValueError):
            root = None
        self.scopes: list[_Scope] = [_Scope(root, "module")]

    def _flag(self, node: ast.stmt | ast.expr, name: str) -> None:
        short = name.removeprefix("builtins.")
        bare_builtin = short != name and hasattr(builtins, short)
        for api in self.apis:
            if matches(name, api) or (bare_builtin and matches(short, api)):
                self.hits.setdefault((node.lineno, node.col_offset, api), None)

    def _resolve(self, name: str) -> tuple[str, str | None]:
        last = len(self.scopes) - 1
        for index in range(last, -1, -1):
            scope = self.scopes[index]
            if scope.kind == "class" and index != last:
                continue
            found = scope.binding(name, module_level=index == 0)
            if found == "import":
                alias = scope.aliases.get(name)
                if alias is None and index < last:
                    alias = scope.later_aliases.get(name)
                return "alias", alias
            if found == "shadow":
                return "shadow", None
            if name in scope.star:
                return "alias", scope.star[name]
            if index < last and name in scope.later_star:
                return "alias", scope.later_star[name]
        return "free", None

    def _imports(self, node: ast.Import | ast.ImportFrom) -> Iterator[tuple[str, str, str]]:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.partition(".")[0]
                yield alias.asname or top, alias.name if alias.asname else top, alias.name
        else:
            base = resolve_relative(self.package, node.level, node.module)
            for alias in node.names:
                full = base if alias.name == "*" else f"{base}.{alias.name}" if base else alias.name
                yield alias.asname or alias.name, full, full

    def _star(self, aliases: dict[str, str], base: str) -> None:
        for api in self.apis:
            if base and api.startswith(base + "."):
                name = api[len(base) + 1 :].partition(".")[0]
                aliases.setdefault(name, f"{base}.{name}")

    def _index_imports(self, node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.expr)):
            return
        scope = self.scopes[-1]
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for local, alias, _ in self._imports(node):
                if local == "*":
                    self._star(scope.later_star, alias)
                else:
                    scope.later_aliases.setdefault(local, alias)
            return
        for child in ast.iter_child_nodes(node):
            self._index_imports(child)

    def visit_Module(self, node: ast.Module) -> None:
        self._index_imports(node)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import | ast.ImportFrom) -> None:
        scope = self.scopes[-1]
        for local, alias, full in self._imports(node):
            if local == "*":
                self._star(scope.star, alias)
            else:
                scope.aliases[local] = alias
            self._flag(node, full)

    visit_ImportFrom = visit_Import

    def visit_Attribute(self, node: ast.Attribute) -> None:
        name = self._dotted(node)
        if name:
            self._flag(node, name)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if not isinstance(node.ctx, ast.Load):
            return
        state, name = self._resolve(node.id)
        if state == "free" and hasattr(builtins, node.id):
            name = node.id
        if name:
            self._flag(node, name)

    def _dotted(self, node: ast.Attribute) -> str | None:
        attrs = []
        current: ast.AST = node
        while isinstance(current, ast.Attribute):
            attrs.append(current.attr)
            current = current.value
        if not isinstance(current, ast.Name):
            return None
        state, root = self._resolve(current.id)
        if state != "alias" or root is None:
            return None
        return ".".join([root, *reversed(attrs)])

    def _enter(self, label: str, node: ast.stmt | ast.expr, kind: str) -> _Scope:
        owner = next(scope for scope in reversed(self.scopes) if not scope.inlined)
        scope = _Scope(owner.take(label, node.lineno), kind)
        self.scopes.append(scope)
        return scope

    def _visit_type_params(self, node: ast.AST) -> None:
        for parameter in getattr(node, "type_params", ()):
            self.visit(parameter)

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        arguments = node.args
        outside = [*arguments.defaults, *(item for item in arguments.kw_defaults if item is not None)]
        if not isinstance(node, ast.Lambda):
            outside[:0] = node.decorator_list
            self._visit_type_params(node)
        outside += [item.annotation for item in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg) if item is not None and item.annotation is not None]
        if not isinstance(node, ast.Lambda) and node.returns is not None:
            outside.append(node.returns)
        for expression in outside:
            self.visit(expression)
        label = "lambda" if isinstance(node, ast.Lambda) else "function:" + node.name
        self._enter(label, node, "function")
        body = [node.body] if isinstance(node, ast.Lambda) else node.body
        for statement in body:
            self._index_imports(statement)
        for statement in body:
            self.visit(statement)
        self.scopes.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function
    visit_Lambda = _function

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_type_params(node)
        for expression in (*node.decorator_list, *node.bases, *(item.value for item in node.keywords)):
            self.visit(expression)
        self._enter("class:" + node.name, node, "class")
        for statement in node.body:
            self.visit(statement)
        self.scopes.pop()

    def _comprehension(self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> None:
        generators = node.generators
        self.visit(generators[0].iter)
        scope = self._enter(_COMPREHENSIONS[type(node)], node, "function")
        scope.inlined = scope.table is None
        for index, generator in enumerate(generators):
            if index:
                self.visit(generator.iter)
            if scope.inlined:
                scope.comprehension_targets.update(
                    target.id for target in ast.walk(generator.target)
                    if isinstance(target, ast.Name) and isinstance(target.ctx, ast.Store)
                )
            self.visit(generator.target)
            for condition in generator.ifs:
                self.visit(condition)
        for part in (node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,):
            if part is not None:
                self.visit(part)
        self.scopes.pop()

    visit_ListComp = _comprehension
    visit_SetComp = _comprehension
    visit_DictComp = _comprehension
    visit_GeneratorExp = _comprehension


def check(rel: str, tree: ast.AST, lines: list[str], package: str, banned: list[BannedApi], source: str | None = None) -> list[Violation]:
    messages: dict[str, str] = {}
    for item in banned:
        messages.setdefault(item.api, item.message)
    scanner = _Scanner(package, list(messages), source if source is not None else "\n".join(lines), rel)
    scanner.visit(tree)
    return [
        Violation(f"banned:{api}", rel, row, messages[api], lines[row - 1].strip())
        for row, _, api in sorted(scanner.hits)
    ]
