from __future__ import annotations

import ast
import sys

from ..messages import tr
from .. import astgrep
from ..checks import banned, boundaries, comments, ruff, strings
from ..architecture import ImportGraph
from ..config import Config
from ..modules import module_name
from .base import Language, Outcome


def _unparsed(rel: str, error: Exception) -> str:
    detail = tr("Line {0}: {1}").format(error.lineno, error.msg) if isinstance(error, SyntaxError) else str(error)
    running = f"{sys.version_info.major}.{sys.version_info.minor}"
    return (
        tr("Skipped syntax tree checks for {0} ({1}). Banned APIs, dependency direction, import graph and bare strings are unchecked. Comments and ruff still run. vibe-engine uses Python {2}. Reinstall with a newer Python for newer syntax.").format(rel, detail, running)
    )


SYNTAX_RULES = frozenset({"ruff:syntax-error", "ruff:invalid-syntax"})


class PythonLanguage(Language):
    name = "python"

    def tool_versions(self) -> dict[str, str]:
        version = astgrep.distribution_version("ruff")
        return {"ruff": version} if version else {}

    def check(self, config: Config, files: list[str], graph: ImportGraph | None = None) -> Outcome:
        outcome = Outcome()
        unparsed: dict[str, Exception] = {}
        sources: dict[str, list[str]] = {}
        banned_rules = [item for item in config.banned_for(self.name) if item.form == "api"]
        pattern_rules = [item for item in config.banned_for(self.name) if item.form == "pattern"]
        boundary_rules = config.boundaries_for(self.name)
        for rel, text in outcome.read_sources(config.root, files):
            lines = text.split("\n")
            sources[rel] = lines
            outcome.violations += comments.check(rel, text, lines, config)
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError) as error:
                unparsed[rel] = error
                continue
            outcome.violations += strings.check(rel, tree, lines, config)
            module, package = module_name(rel, config.source_roots)
            if graph is not None:
                graph.add_python(rel, tree, module, package)
            scoped = [item for item in banned_rules if item.applies_to(rel)]
            if scoped:
                outcome.violations += banned.check(rel, tree, lines, package, scoped, text)
            outcome.violations += boundaries.check(rel, tree, lines, module, package, boundary_rules)
        if pattern_rules and sources:
            rules, index = astgrep.banned_rules(pattern_rules, ("python",))
            matches, errors = astgrep.scan(config.root, rules, list(sources))
            outcome.errors += errors
            outcome.violations += astgrep.banned_violations(matches, index, sources)
        if config.ruff_enabled:
            found, ruff_error = ruff.check(config, sources)
            outcome.violations += found
            if ruff_error:
                outcome.errors.append(ruff_error)
        broken = {violation.path for violation in outcome.violations if violation.rule in SYNTAX_RULES}
        outcome.notices += [_unparsed(rel, error) for rel, error in unparsed.items() if rel not in broken]
        return outcome
