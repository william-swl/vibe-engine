from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from fnmatch import fnmatchcase
from gettext import NullTranslations
from pathlib import Path

from . import install_state
from .config import Config, ConfigError
from .files import discover, find_named, git, git_root, write_atomic
from .messages import translations

PYTHON_DIRS = ("__pycache__", ".venv", ".pytest_cache", ".mypy_cache", ".ruff_cache")
NODE_DIRS = ("node_modules",)
CACHE_DIRS = frozenset((*PYTHON_DIRS, *NODE_DIRS, ".next", ".turbo"))
LOCAL_FILES = frozenset({".DS_Store", ".env", ".env.local"})
PYTHON_MARKERS = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "Pipfile")
BOM = b"\xef\xbb\xbf"


@dataclass(frozen=True)
class Candidate:
    kind: str
    target: str
    path: str

    @property
    def rule(self) -> str:
        return "/" + _literal(self.target)


@dataclass(frozen=True)
class IgnoreFile:
    path: Path
    original: bytes | None

    @classmethod
    def read(cls, root: Path, lang: NullTranslations) -> IgnoreFile:
        path = root / ".gitignore"
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ConfigError(lang.gettext("The root .gitignore must be a regular file."))
        return cls(path, path.read_bytes() if path.exists() else None)

    def missing(self, rules: list[str]) -> list[str]:
        content = (self.original or b"").removeprefix(BOM)
        existing = {line.rstrip(b"\r ") for line in content.split(b"\n")}
        return [rule for rule in rules if rule.encode("utf-8", errors="surrogateescape") not in existing]

    def write(self, rules: list[str], lang: NullTranslations) -> None:
        if self.read(self.path.parent, lang).original != self.original:
            raise ConfigError(lang.gettext(".gitignore changed during confirmation. Run vibe-engine ignore again."))
        content = self.original or b""
        bom = BOM if content.startswith(BOM) else b""
        body = content.removeprefix(BOM)
        newline = b"\r\n" if b"\r\n" in body else b"\n"
        imported = newline.join(rule.encode("utf-8", errors="surrogateescape") for rule in rules)
        write_atomic(self.path, bom + imported + newline + (newline + body if body else b""))


def _candidate(path: str) -> Candidate | None:
    *parents, name = path.split("/")
    for index, parent in enumerate(parents):
        if parent in CACHE_DIRS:
            target = "/".join(parents[:index + 1])
            return Candidate(parent + "/", target + "/", path)
    if name in LOCAL_FILES or name.endswith((".pyc", ".pyo", ".pyd")):
        kind = name if name in LOCAL_FILES else "*.py[cod]"
        return Candidate(kind, path, path)
    return None


def _literal(path: str) -> str:
    return re.sub(r"([\\*?\[\] ])", r"\\\1", path)


def _candidates(root: Path, lang: NullTranslations) -> list[Candidate]:
    listed = git(root, "ls-files", "--others", "--exclude-standard", "-z", "--")
    if listed.returncode:
        raise ConfigError(lang.gettext("Could not scan Git ignore rules ({error}).").format(error=listed.stderr.strip()))
    return [item for path in listed.stdout.split("\0") if "\n" not in path and "\r" not in path
            and (item := _candidate(path)) is not None]


def _exceptions(root: Path, candidates: list[Candidate], lang: NullTranslations) -> set[Candidate]:
    if not candidates:
        return set()
    directory_paths = {item.target.removesuffix("/") for item in candidates if item.target.endswith("/")}
    paths = "\0".join([*(item.path for item in candidates), *sorted(directory_paths)]) + "\0"
    result = git(root, "check-ignore", "--no-index", "--verbose", "--non-matching", "-z", "--stdin", stdin=paths)
    if result.returncode not in (0, 1):
        raise ConfigError(lang.gettext("Could not scan Git ignore rules ({error}).").format(error=result.stderr.strip()))
    fields = result.stdout.split("\0")
    exceptions = {path for pattern, path in zip(fields[2::4], fields[3::4]) if pattern.startswith("!")}
    return {item for item in candidates if item.path in exceptions or item.target.removesuffix("/") in exceptions}


def _declared_scopes(root: Path, lang: NullTranslations, *, has_git: bool = True) -> set[tuple[str, bool]]:
    files = {".gitignore"}
    if has_git:
        listed = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", ":(glob)**/.gitignore")
        if listed.returncode:
            raise ConfigError(lang.gettext("Could not scan Git ignore rules ({error}).").format(error=listed.stderr.strip()))
        files.update(filter(None, listed.stdout.split("\0")))
    scopes: set[tuple[str, bool]] = set()
    for name in files:
        path = root / name
        if path.is_symlink() or not path.is_file():
            continue
        lines = path.read_bytes().removeprefix(BOM).decode("utf-8", errors="surrogateescape").split("\n")
        for line in lines:
            rule = line.removesuffix("\r").rstrip(" ")
            pattern = rule[1:].strip("/")
            if rule.startswith("!"):
                scopes.update(_exception_scopes(name.rpartition("/")[0], pattern, rule.endswith("/")))
    return scopes


def _exception_scopes(folder: str, pattern: str, directory: bool) -> set[tuple[str, bool]]:
    if CACHE_DIRS.intersection(folder.split("/")):
        return {(folder, False)}
    parent, _, leaf = pattern.rpartition("/")
    prefix = re.split(r"[\\*?\[]", parent, maxsplit=1)[0]
    wildcard = prefix != parent
    if wildcard:
        prefix = prefix.rpartition("/")[0]
    scope = "/".join(part for part in (folder, prefix) if part)
    if wildcard or CACHE_DIRS.intersection(scope.split("/")) or "**" in pattern:
        return {(scope, wildcard or "**" in pattern)}
    if not parent and not directory:
        return set()
    return {("/".join(filter(None, (scope, cache))), False) for cache in CACHE_DIRS if fnmatchcase(cache, leaf)}


def _directory_conflict(target: str, scopes: set[tuple[str, bool]]) -> bool:
    target = target.rstrip("/")
    return any(not scope or target == scope or target.startswith(scope + "/") or scope.startswith(target + "/")
               for scope, _ in scopes)


def _init_rules(config: Config) -> list[str]:
    rules = [".DS_Store"]
    sources = discover(config)
    if sources.get("python") or find_named(config, PYTHON_MARKERS):
        rules.extend(("*.py[cod]", *(name + "/" for name in PYTHON_DIRS)))
    if find_named(config, ("package.json",), js=True):
        rules.extend(name + "/" for name in NODE_DIRS)
    return rules


def pending_defaults(config: Config) -> tuple[IgnoreFile, list[str]]:
    root = config.root
    located = git_root(root)
    lang = translations()
    try:
        target = IgnoreFile.read(root, lang)
        wanted = target.missing(_init_rules(config))
        protected = _default_exceptions(root, wanted, lang, has_git=located is not None)
        wanted = [rule for rule in wanted if rule not in protected]
        return target, wanted
    except OSError as error:
        raise ConfigError(lang.gettext("Could not update .gitignore ({error}).").format(error=error)) from error


def import_defaults(config: Config) -> list[str]:
    target, wanted = pending_defaults(config)
    if not wanted:
        return []
    lang = translations()
    try:
        target.write(wanted, lang)
    except OSError as error:
        raise ConfigError(lang.gettext("Could not update .gitignore ({error}).").format(error=error)) from error
    return [lang.ngettext("Added {count} common rule to .gitignore.", "Added {count} common rules to .gitignore.",
                          len(wanted)).format(count=len(wanted))]


def _default_exceptions(root: Path, rules: list[str], lang: NullTranslations, *, has_git: bool) -> set[str]:
    protected: set[str] = set()
    if has_git and rules:
        candidates = [item for item in _candidates(root, lang) if item.kind in rules]
        protected.update(item.kind for item in _exceptions(root, candidates, lang))
    dirs = [rule for rule in rules if rule.endswith("/")]
    if dirs:
        for scope, wildcard in _declared_scopes(root, lang, has_git=has_git):
            protected.update(rule for rule in dirs if wildcard or rule.rstrip("/") in scope.split("/"))
    return protected


def _suggestions(root: Path, target: IgnoreFile, lang: NullTranslations) -> dict[str, str]:
    candidates = _candidates(root, lang)
    protected = {item.rule for item in _exceptions(root, candidates, lang)}
    scopes = _declared_scopes(root, lang) if any(item.kind.endswith("/") for item in candidates) else set()
    suggestions: dict[str, str] = {}
    for item in candidates:
        if item.rule not in protected and not (item.kind.endswith("/") and _directory_conflict(item.target, scopes)):
            suggestions.setdefault(item.rule, item.path)
    return {rule: suggestions[rule] for rule in target.missing(sorted(suggestions))}


def _display(value: str) -> str:
    return value if value.isprintable() else repr(value)


def run(folder: Path, *, apply: bool) -> int:
    root = git_root(folder)
    lang = translations()
    if root is None:
        raise ConfigError(lang.gettext("Run this command in a Git worktree or pass --root PATH."))
    try:
        return _review(root, apply, lang)
    except OSError as error:
        raise ConfigError(lang.gettext("Could not update .gitignore ({error}).").format(error=error)) from error


def _review(root: Path, apply: bool, lang: NullTranslations) -> int:
    target = IgnoreFile.read(root, lang)
    suggestions = _suggestions(root, target, lang)
    if not suggestions:
        print(lang.gettext("No missing .gitignore rules found."))
        return 0
    print(lang.gettext("Suggested .gitignore rules"))
    for rule, path in suggestions.items():
        print(f"  {_display(rule)}\n    " + lang.gettext("Found {path}").format(path=_display(path)))
    if not apply and not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(lang.gettext("Run vibe-engine ignore --apply to add these rules."))
        return 0
    if not apply and not _confirmed(lang):
        print(lang.gettext("Cancelled. No rules written."))
        return 0
    with install_state.locked(root):
        target.write(list(suggestions), lang)
    count = len(suggestions)
    print(lang.ngettext("Added {count} rule to .gitignore.", "Added {count} rules to .gitignore.", count).format(count=count))
    return 0


def _confirmed(lang: NullTranslations) -> bool:
    from .ui import confirm

    try:
        return confirm(lang.gettext("Add these rules to .gitignore?"), default=False)
    except (EOFError, KeyboardInterrupt):
        return False
