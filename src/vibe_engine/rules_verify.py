from __future__ import annotations

import ast
import posixpath
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from .messages import tr
from .config import LANGUAGE_EXTENSIONS, BannedApi, Boundary, Config
from .files import discover
from .jsresolve import Resolver
from .languages import REGISTRY
from .languages.js import JsLanguage

CHECK_NAME = "_rule_check"


@dataclass(frozen=True)
class Failure:
    rule: str
    message: str


def _quiet(config: Config, root: Path, item: BannedApi | Boundary) -> Config:
    return replace(
        config,
        root=root,
        paths=(".",),
        exclude=(),
        source_roots=(".",),
        staged_paths=None,
        languages=(item.lang,),
        comment_ban=False,
        no_suppression=False,
        docstrings="allow",
        ruff_enabled=False,
        shellcheck_enabled=False,
        comment_exclude=(),
        commands=(),
        banned=tuple(entry for entry in config.banned if entry is item),
        boundaries=tuple(entry for entry in config.boundaries if entry is item),
    )


def _location(item: BannedApi | Boundary, resolver: Resolver | None) -> str | None:
    default_extension = LANGUAGE_EXTENSIONS[item.lang][0]
    if isinstance(item, BannedApi) and item.syntax == "typescript":
        default_extension = ".ts"
    extension = item.example_extension or default_extension
    if isinstance(item, Boundary):
        if "@" in item.source and (resolver is None or resolver.workspace_path(item.source) is None):
            return None
        folder = resolver.directory(item.source) if resolver is not None else item.source.replace(".", "/")
        return f"{folder}/{CHECK_NAME}{extension}"
    folder = item.paths[0].strip("/").removeprefix("./") if item.paths else ""
    rel = f"{folder}/{CHECK_NAME}{extension}" if folder and folder != "." else f"{CHECK_NAME}{extension}"
    return rel if item.applies_to(rel) else None


def _escapes(rel: str) -> bool:
    normal = posixpath.normpath(rel)
    return normal.startswith(("../", "/")) or normal == ".."


def _hits(config: Config, item: BannedApi | Boundary, snippet: str, rel: str, resolver: Resolver | None) -> list[str]:
    if item.lang == "python":
        ast.parse(snippet, filename=rel)
    with tempfile.TemporaryDirectory(prefix="vibe-engine-rule-") as folder:
        root = Path(folder)
        target = root / rel
        if root.resolve() not in target.resolve().parents:
            raise RuntimeError(tr("Example path outside project"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(snippet if snippet.endswith("\n") else snippet + "\n", encoding="utf-8")
        scoped = _quiet(config, root, item)
        language = REGISTRY[item.lang]
        files = discover(scoped)[item.lang]
        if isinstance(language, JsLanguage):
            outcome = language.check(scoped, files, resolver=resolver)
        else:
            outcome = language.check(scoped, files)
    if outcome.errors:
        raise RuntimeError(tr("; ").join(outcome.errors[:2]))
    prefix = f"boundary:{item.source}" if isinstance(item, Boundary) else "banned:"
    mine = [violation.rule for violation in outcome.violations if violation.rule.startswith(prefix)]
    if isinstance(item, BannedApi) and prefix == "banned:":
        mine = [rule for rule in mine if rule == f"banned:{item.api}" or rule.startswith(f"banned:{item.api}.")]
    return mine


def _name(item: BannedApi | Boundary) -> str:
    return f"boundary:{item.source}" if isinstance(item, Boundary) else f"banned:{item.api}"


def verify_rule(config: Config, item: BannedApi | Boundary) -> list[Failure]:
    if not item.bad and not item.good:
        return []
    resolver = Resolver(config) if isinstance(item, Boundary) and item.lang == "js" else None
    rel = _location(item, resolver)
    name = _name(item)
    if rel is not None and _escapes(rel):
        return [Failure(name, tr("Example not run. Check paths and source for absolute paths or .. components."))]
    if rel is None:
        return [Failure(name, tr("Cannot infer a test path for the rule examples."))]
    failures = []
    for label, snippet, expect in (("bad", item.bad, True), ("good", item.good, False)):
        if not snippet:
            continue
        try:
            hits = _hits(config, item, snippet, rel, resolver)
        except (RuntimeError, SyntaxError) as error:
            failures.append(Failure(name, tr("Error checking {0} example: {1}").format(label, error)))
            continue
        if expect and not hits:
            failures.append(Failure(name, tr("The rule missed the bad example. Review the rule and example.")))
        if not expect and hits:
            failures.append(Failure(name, tr("The rule incorrectly matched the good example.")))
    return failures


def verify(config: Config) -> list[Failure]:
    found = []
    rules: tuple[BannedApi | Boundary, ...] = (*config.banned, *config.boundaries)
    for item in rules:
        found += verify_rule(config, item)
    return found


def diagnostic_ids(config: Config) -> dict[str, set[str]]:
    ids: dict[str, set[str]] = {}
    for ban in config.banned:
        name = _name(ban)
        members = ids.setdefault(name, {name})
        if ban.form == "import":
            members.update(f"{name}.{member}" for member in ban.names)
    for boundary in config.boundaries:
        name = _name(boundary)
        ids[name] = {name}
    return ids


def unproven(config: Config) -> list[str]:
    rules: tuple[BannedApi | Boundary, ...] = (*config.banned, *config.boundaries)
    return [_name(item) for item in rules if not item.bad]
