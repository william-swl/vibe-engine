from __future__ import annotations

from .. import astgrep
from ..checks import shellcheck, shellcomments
from ..architecture import ImportGraph
from ..config import Config
from .base import Language, Outcome

COMMENT_RULE_ID = "comment"
COMMENT_RULE = {"id": COMMENT_RULE_ID, "language": "bash", "rule": {"kind": "comment"}}


class ShellLanguage(Language):
    name = "shell"

    def tool_versions(self) -> dict[str, str]:
        versions = {
            "ast-grep": astgrep.distribution_version("ast-grep-cli"),
            "shellcheck": astgrep.distribution_version("shellcheck-py"),
        }
        return {tool: version for tool, version in versions.items() if version}

    def check(self, config: Config, files: list[str], graph: ImportGraph | None = None) -> Outcome:
        outcome = Outcome()
        if not files:
            return outcome
        sources = {rel: (config.root / rel).read_text(encoding="utf-8", errors="replace").split("\n") for rel in files}
        rules = []
        if config.comment_ban or config.no_suppression or config.docstrings == "ban":
            rules.append(COMMENT_RULE)
        banned, index = astgrep.banned_rules(list(config.banned_for(self.name)), ("bash",))
        rules += banned
        matches, errors = astgrep.scan(config.root, rules, files)
        outcome.errors += errors
        commented = [match for match in matches if match.rule == COMMENT_RULE_ID]
        for rel in files:
            own = [match for match in commented if match.path == rel]
            if own:
                outcome.violations += shellcomments.check(rel, own, sources[rel], config)
        outcome.violations += astgrep.banned_violations(matches, index, sources)
        if config.shellcheck_enabled:
            found, errors = shellcheck.check(config, files, sources)
            outcome.violations += found
            outcome.errors += errors
        return outcome
