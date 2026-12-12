from __future__ import annotations

import re

from ..messages import tr
from .. import astgrep
from ..architecture import ImportGraph
from ..checks import jscomments
from ..config import BannedApi, Boundary, Config
from ..jsresolve import Resolver, crosses, inside
from ..model import Violation
from .base import Language, Outcome

AST_LANGUAGES = ("typescript", "tsx", "javascript")
_JS_SPACE = r"(?:\s|/\*.*?\*/|//[^\n]*\n)*"
_STRING = r"([\"'`])((?:\\.|(?!\1).)*)\1"
_LITERAL = re.compile(rf"^require{_JS_SPACE}\({_JS_SPACE}{_STRING}{_JS_SPACE},?{_JS_SPACE}\)$", re.DOTALL)
_DYNAMIC_LITERAL = re.compile(rf"^import{_JS_SPACE}\({_JS_SPACE}{_STRING}{_JS_SPACE}[,)]", re.DOTALL)
_TYPE_SPECIFIER = r"type\s+[\w$]+(?:\s+as\s+[\w$]+)?"
_NAMED_TYPES = rf"\{{\s*{_TYPE_SPECIFIER}(?:\s*,\s*{_TYPE_SPECIFIER})*\s*,?\s*\}}\s+from\b"

_JSDOC_DECLARATIONS = (
    "export_statement", "function_declaration", "generator_function_declaration", "class_declaration",
    "lexical_declaration", "variable_declaration", "method_definition", "pair", "decorator",
)
_JS_FIELDS = ("field_definition",)
_TS_DECLARATIONS = (
    "abstract_class_declaration", "public_field_definition", "method_signature", "abstract_method_signature",
    "property_signature", "interface_declaration", "type_alias_declaration", "enum_declaration",
    "ambient_declaration", "internal_module", "module", "function_signature",
)


def _jsdoc_rule(kinds: tuple[str, ...]) -> dict:
    return {
        "kind": "comment",
        "regex": r"^/\*\*",
        "not": {"regex": r"^/\*+/$"},
        "precedes": {"any": [{"kind": kind} for kind in kinds], "stopBy": "neighbor"},
    }


def _comment_rules(config: Config) -> list[dict]:
    rules = []
    docstrings = config.comment_ban or config.docstrings != "allow"
    for language in AST_LANGUAGES:
        if docstrings or config.no_suppression:
            rules.append({"id": f"comment|{language}", "language": language, "rule": {"kind": "comment"}})
        if docstrings:
            kinds = _JSDOC_DECLARATIONS + (_JS_FIELDS if language == "javascript" else _TS_DECLARATIONS)
            rules.append({"id": f"jsdoc|{language}", "language": language, "rule": _jsdoc_rule(kinds)})
        if config.docstrings == "public":
            rules.append({"id": f"exported|{language}", "language": language, "rule": _jsdoc_rule(("export_statement",))})
    return rules


def _source_rules(include_types: bool = False) -> list[dict]:
    rules = []
    for language in AST_LANGUAGES:
        for kind in ("import", "export"):
            body = {"kind": "string", "inside": {"kind": f"{kind}_statement", "field": "source"}}
            rules.append({"id": f"src-{kind}|{language}", "language": language, "rule": body})
            if include_types and language != "javascript":
                typed = {**body, "inside": {"kind": f"{kind}_statement", "field": "source", "regex": rf"^{kind}\s*(?:\btype(?:\s+[\w$]+\s+from\b|\s*[{{*])|{_NAMED_TYPES})"}}
                rules.append({"id": f"type-{kind}|{language}", "language": language, "rule": typed})
        rules.append({"id": f"src-require|{language}", "language": language, "rule": {"kind": "call_expression", "has": {"kind": "identifier", "field": "function", "regex": "^require$"}}})
        rules.append({"id": f"src-dynamic|{language}", "language": language, "rule": {"kind": "call_expression", "has": {"kind": "import", "field": "function"}}})
    return rules


def _specifier(match: astgrep.Match) -> str | None:
    kind = match.rule.split("|")[0]
    if kind in ("src-import", "src-export", "type-import", "type-export"):
        text = match.text
        return text[1:-1] if len(text) >= 2 and text[0] in "\"'`" else None
    pattern = _DYNAMIC_LITERAL if kind == "src-dynamic" else _LITERAL
    found = pattern.match(match.text.strip())
    if not found or "${" in found.group(2):
        return None
    return found.group(2)


def _module_matches(spec: str, module: str) -> bool:
    return spec == module or spec.startswith(module + "/")


class JsLanguage(Language):
    name = "js"

    def tool_versions(self) -> dict[str, str]:
        version = astgrep.distribution_version("ast-grep-cli")
        return {"ast-grep": version} if version else {}

    def check(
        self, config: Config, files: list[str], graph: ImportGraph | None = None, *, resolver: Resolver | None = None,
    ) -> Outcome:
        outcome = Outcome()
        sources = {rel: text.split("\n") for rel, text in outcome.read_sources(config.root, files)}
        if not sources:
            return outcome
        banned = list(config.banned_for(self.name))
        by_source = [item for item in banned if item.form == "import" and not item.names]
        by_syntax = [item for item in banned if item not in by_source]
        boundaries = list(config.boundaries_for(self.name))
        rules = _comment_rules(config)
        if by_source or boundaries or graph is not None:
            rules += _source_rules(graph is not None)
        syntax_rules, index = astgrep.banned_rules(by_syntax, AST_LANGUAGES)
        matches, errors = astgrep.scan(config.root, rules + syntax_rules, list(sources))
        outcome.errors += errors
        comments: dict[str, list[astgrep.Match]] = {}
        docstrings: dict[tuple[str, str], set[tuple[int, int]]] = {}
        specifiers: dict[str, list[tuple[int, str]]] = {}
        typed_locations = {(match.path, match.line, match.column) for match in matches if match.rule.startswith("type-")}
        for match in matches:
            kind = match.rule.split("|")[0]
            if kind == "comment":
                comments.setdefault(match.path, []).append(match)
            elif kind in ("jsdoc", "exported"):
                docstrings.setdefault((kind, match.path), set()).add((match.line, match.column))
            elif kind.startswith("src-"):
                spec = _specifier(match)
                if spec:
                    specifiers.setdefault(match.path, []).append((match.line, spec))
                    if graph is not None:
                        graph.add_js(match.path, match.line, spec, kind in ("src-import", "src-export") and (match.path, match.line, match.column) in typed_locations)
        for rel, found in comments.items():
            outcome.violations += jscomments.check(
                rel, found, docstrings.get(("jsdoc", rel), set()), docstrings.get(("exported", rel), set()), sources[rel], config,
            )
        outcome.violations += astgrep.banned_violations(matches, index, sources)
        outcome.violations += self._source_violations(config, specifiers, sources, by_source, boundaries, graph.js_resolver if graph else resolver)
        return outcome

    def _source_violations(
        self,
        config: Config,
        specifiers: dict[str, list[tuple[int, str]]],
        sources: dict[str, list[str]],
        by_source: list[BannedApi],
        boundaries: list[Boundary],
        resolver: Resolver | None = None,
    ) -> list[Violation]:
        if resolver is None and boundaries and specifiers:
            resolver = Resolver(config)
        found = []
        for rel, entries in specifiers.items():
            lines = sources[rel]
            for row, spec in sorted(set(entries)):
                text = lines[row - 1].strip()
                for item in by_source:
                    if item.applies_to(rel) and _module_matches(spec, item.api):
                        found.append(Violation(f"banned:{item.api}", rel, row, item.message, text))
                if resolver is None:
                    continue
                for boundary in boundaries:
                    if not inside(resolver, rel, boundary.source):
                        continue
                    crossed = next((entry for entry in boundary.forbidden if crosses(resolver, spec, rel, entry)), None)
                    if crossed:
                        message = tr("{0} ({1} must not depend on {2})").format(boundary.message, boundary.source, crossed)
                        found.append(Violation(f"boundary:{boundary.source}", rel, row, message, text))
        return found
