from __future__ import annotations

import ast
import sys

from .. import astgrep
from ..checks import banned, boundaries, comments, ruff, strings
from ..architecture import ImportGraph
from ..config import Config
from ..modules import module_name
from .base import Language, Outcome


def _unparsed(rel: str, error: Exception) -> str:
    detail = f"第 {error.lineno} 行：{error.msg}" if isinstance(error, SyntaxError) else str(error)
    running = f"{sys.version_info.major}.{sys.version_info.minor}"
    return (
        f"{rel} 的语法树检查被跳过（{detail}）：禁用 API、依赖方向、导入图和裸字符串没有覆盖它，注释和 ruff 检查照常。"
        f"vibe-engine 运行在 Python {running}，文件若用了更新的语法，用更新的 Python 重装 vibe-engine 即可消除这条提示。"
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
        for rel in files:
            text = (config.root / rel).read_text(encoding="utf-8", errors="replace")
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
        if pattern_rules and files:
            rules, index = astgrep.banned_rules(pattern_rules, ("python",))
            matches, errors = astgrep.scan(config.root, rules, files)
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
