from __future__ import annotations

import hashlib
import re
import shlex
import sys
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Callable, Optional

from .messages import tr
from . import pytest_batch

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

CONFIG_NAME = "engine.toml"
BASELINE_NAME = ".engine/baseline.json"
GATES = ("hook", "commit", "ci")
DEFAULT_COMMAND_GATES = ("commit", "ci")
DEFAULT_COMMAND_TIMEOUT = 120
IMPORT_CYCLE = "engine:import-cycle"
DEFAULT_RUFF_SELECT = ("F", "E9", "B", "PLE")
SHELLCHECK_SEVERITIES = ("error", "warning", "info", "style")
DEFAULT_SHELLCHECK_SEVERITY = "info"
SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".engine",
        ".tox",
        ".nox",
        ".pixi",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        "site-packages",
    }
)
JS_BUILD_DIRS = frozenset({"build", "dist", "out", "coverage", ".next", ".turbo"})
API_PATTERN = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*$")
DOCSTRING_MODES = ("allow", "public", "ban")
ON_EDIT_MODES = ("off", "hard", "all")
RECEIPT_MODES = ("changes", "always", "never")
DEFAULT_LANG = "python"
LANGUAGE_EXTENSIONS = {
    "python": (".py",),
    "shell": (".sh", ".bash", ".ksh", ".zsh"),
    "js": (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"),
}
GENERATED_SUFFIXES = (".min.js", ".min.mjs", ".min.cjs")
FORM_LANGUAGES = {
    "api": ("python",),
    "command": ("shell",),
    "import": ("js",),
    "call": ("js",),
    "pattern": ("python", "shell", "js"),
}
BOUNDARY_LANGUAGES = ("python", "js")
MODULE_PATTERN = re.compile(r"^[@\w./:-]+$")
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_$][\w$]*$")
JS_CALL_PATTERN = re.compile(r"^[A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)*$")
COMMAND_PATTERN = re.compile(r"^[\w./+:-]+$")
NAME_PATTERN = re.compile(r"^[A-Za-z_][\w.-]*$")
KNOWN_LANGUAGES = tuple(LANGUAGE_EXTENSIONS)


class ConfigError(Exception):
    pass


def normalize_path_prefix(prefix: str) -> str:
    return prefix.strip("/").removeprefix("./") or "."


def under(rel: str, prefix: str) -> bool:
    prefix = normalize_path_prefix(prefix)
    return prefix == "." or rel == prefix or rel.startswith(prefix + "/")


def language_of(rel: str) -> str | None:
    for name, extensions in LANGUAGE_EXTENSIONS.items():
        if rel.endswith(extensions):
            return name
    return None


def advice(why: str, instead: str) -> str:
    return tr("{0} Instead: {1}").format(why.strip(), instead.strip())


@dataclass(frozen=True)
class BannedApi:
    api: str
    why: str
    instead: str
    paths: tuple[str, ...] = ()
    except_paths: tuple[str, ...] = ()
    lang: str = DEFAULT_LANG
    form: str = "api"
    pattern: str = ""
    names: tuple[str, ...] = ()
    bad: str = ""
    good: str = ""
    origin: str = ""
    example_extension: str = ""
    syntax: str = ""

    @property
    def message(self) -> str:
        return advice(self.why, self.instead)

    @property
    def scope(self) -> tuple:
        return (
            self.lang, self.form, self.api, self.pattern, self.syntax, frozenset(self.names),
            frozenset(map(normalize_path_prefix, self.paths)), frozenset(map(normalize_path_prefix, self.except_paths)),
        )

    def applies_to(self, rel: str) -> bool:
        if self.paths and not any(under(rel, prefix) for prefix in self.paths):
            return False
        return not any(under(rel, prefix) for prefix in self.except_paths)


@dataclass(frozen=True)
class Boundary:
    source: str
    forbidden: tuple[str, ...]
    why: str
    instead: str
    lang: str = DEFAULT_LANG
    bad: str = ""
    good: str = ""
    origin: str = ""
    example_extension: str = ""

    @property
    def message(self) -> str:
        return advice(self.why, self.instead)

    @property
    def scope(self) -> tuple:
        return (self.lang, self.source, frozenset(self.forbidden))


@dataclass(frozen=True)
class Frozen:
    paths: tuple[str, ...]
    why: str
    instead: str
    until: date | None

    def active(self, today: date) -> bool:
        return self.until is None or self.until >= today


@dataclass(frozen=True)
class Guidance:
    rule: str
    instead: str


@dataclass(frozen=True)
class Command:
    name: str
    run: str
    gates: tuple[str, ...] = DEFAULT_COMMAND_GATES
    timeout: int = DEFAULT_COMMAND_TIMEOUT
    files: tuple[str, ...] = ()
    feature: str = ""
    verify: bool = False
    pytest_batch: str = ""
    pytest_select: bool | None = None
    defer_to_commit: bool = False

    @property
    def selects_pytest(self) -> bool:
        if self.verify or self.pytest_batch:
            return False
        if self.pytest_select is not None:
            return self.pytest_select
        return self.files in ((), ("**/*.py",)) and bool(re.fullmatch(r"(?:python3? -m pytest|pytest)(?: -(?:x|q))*", self.run))

    @property
    def defers_hook_evidence(self) -> bool:
        return self.defer_to_commit or (
            bool(self.pytest_batch) and "hook" not in self.gates and {"commit", "ci"} <= set(self.gates)
        )


@dataclass(frozen=True)
class Loosened:
    what: str
    why: str
    date: str


@dataclass(frozen=True)
class Mypy:
    enabled: bool = False
    command: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    gates: tuple[str, ...] = DEFAULT_COMMAND_GATES
    timeout: int = 300
    targets_from_paths: bool = False

    def covers(self, path: str) -> bool:
        return any(under(path, target) for target in self.targets)


@dataclass(frozen=True)
class TscConfig:
    enabled: bool = False
    command: tuple[str, ...] = ()
    project: str = "tsconfig.json"
    gates: tuple[str, ...] = GATES
    timeout: int = 60


@dataclass(frozen=True)
class Docs:
    enabled: bool = False
    paths: tuple[str, ...] = ("docs", "README.md")
    exclude: tuple[str, ...] = ()
    absolute: str = "resolve"

    def covers(self, path: str) -> bool:
        return self.enabled and path.lower().endswith(".md") and any(
            under(path, prefix) for prefix in self.paths
        ) and not any(under(path, prefix) for prefix in self.exclude)


@dataclass(frozen=True)
class GitWorkflow:
    mode: str = "off"
    remote: str = "origin"
    base: str = "main"
    changed_checks: bool = field(default=False, compare=False)

    @property
    def base_ref(self) -> str:
        return f"refs/heads/{self.base}"

    @property
    def remote_ref(self) -> str:
        return f"refs/remotes/{self.remote}/{self.base}"


@dataclass(frozen=True)
class DependencyRoot:
    path: str
    manager: str
    args: tuple[str, ...] = ()


@dataclass(frozen=True)
class DevelopmentPlans:
    directory: str = "internal"
    git_tracked: bool = False


@dataclass(frozen=True)
class Config:
    root: Path
    paths: tuple[str, ...]
    exclude: tuple[str, ...]
    source_roots: tuple[str, ...]
    languages: tuple[str, ...]
    comment_ban: bool
    no_suppression: bool
    allow_comment_patterns: tuple[str, ...]
    docstrings: str
    ruff_enabled: bool
    ruff_extend_select: tuple[str, ...]
    ruff_select: tuple[str, ...] | None
    shellcheck_enabled: bool
    shellcheck_severity: str
    comment_exclude: tuple[str, ...]
    hook_autofix: bool
    hook_receipt: str
    hook_on_edit: str
    banned: tuple[BannedApi, ...]
    boundaries: tuple[Boundary, ...]
    guidance: tuple[Guidance, ...]
    commands: tuple[Command, ...]
    shellcheck_enable: tuple[str, ...] = ()
    init_skip_commands: tuple[str, ...] = ()
    init_commit_msg: bool | None = None
    init_agents: tuple[str, ...] | None = None
    init_generate_ci: bool = True
    import_cycles: bool = False
    frozen: tuple[Frozen, ...] = ()
    mypy: Mypy = Mypy()
    tsc: TscConfig = TscConfig()
    docs: Docs = Docs()
    loosened: tuple[Loosened, ...] = ()
    extends: tuple[str, ...] = ()
    shared_digests: tuple[tuple[str, str], ...] = ()
    staged_paths: tuple[str, ...] | None = None
    dependency_roots: tuple[DependencyRoot, ...] | None = None
    git_workflow: GitWorkflow = GitWorkflow()
    development_plans: DevelopmentPlans | None = None

    @property
    def shared_rule_names(self) -> dict[str, list[str]]:
        found: dict[str, set[str]] = {}
        for item in self.banned:
            if item.origin:
                found.setdefault(item.origin, set()).add(f"banned:{item.api}")
        for boundary in self.boundaries:
            if boundary.origin:
                found.setdefault(boundary.origin, set()).add(f"boundary:{boundary.source}")
        return {ref: sorted(names) for ref, names in sorted(found.items())}

    @property
    def active_rule_names(self) -> set[str]:
        return {f"banned:{item.api}" for item in self.banned} | {f"boundary:{item.source}" for item in self.boundaries}

    def banned_for(self, lang: str) -> tuple[BannedApi, ...]:
        return tuple(item for item in self.banned if item.lang == lang)

    def boundaries_for(self, lang: str) -> tuple[Boundary, ...]:
        return tuple(item for item in self.boundaries if item.lang == lang)

    def in_scope(self, rel: str) -> bool:
        return language_of(rel) in self.languages and self.in_paths(rel)

    def in_paths(self, rel: str) -> bool:
        if not any(under(rel, prefix) for prefix in self.paths):
            return False
        return not any(under(rel, prefix) for prefix in self.exclude)


def _known(table: dict, allowed: set, where: str) -> None:
    extra = sorted(set(table) - allowed)
    if extra:
        raise ConfigError(tr("Unknown fields in {0}: {1}").format(where, ', '.join(extra)))


def _table(data: dict, key: str) -> dict:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(tr("[{0}] must be a table").format(key))
    return value


def _tables(data: dict, key: str) -> list:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ConfigError(tr("[[{0}]] must be an array of tables").format(key))
    return value


def _strings(table: dict, key: str, default: tuple, where: str) -> tuple[str, ...]:
    value = table.get(key, default)
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ConfigError(tr("{0}.{1} must be a list of strings").format(where, key))
    return tuple(value)


def _string(table: dict, key: str, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(tr("{0} requires {1}").format(where, key))
    return value


def _flag(table: dict, key: str, default: bool, where: str) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(tr("{0}.{1} must be true or false").format(where, key))
    return value


def _advice_fields(item: dict, where: str) -> tuple[str, str]:
    if "message" in item:
        raise ConfigError(tr("Replace message in {0} with why and instead").format(where))
    why = _string(item, "why", where)
    instead = _string(item, "instead", where)
    if why.strip() == instead.strip():
        raise ConfigError(tr("{0} needs an alternative distinct from why").format(where))
    return why, instead


def _example(item: dict, key: str, where: str) -> str:
    value = item.get(key, "")
    if not isinstance(value, str):
        raise ConfigError(tr("{0}.{1} must be a code string").format(where, key))
    return value


def _example_extension(item: dict, lang: str, where: str) -> str:
    if "example_extension" not in item:
        return ""
    value = item["example_extension"]
    if lang != "js" or value not in (".js", ".ts", ".tsx"):
        raise ConfigError(tr("{0}.example_extension requires JS and .js, .ts or .tsx").format(where))
    return value


def _lang(item: dict, where: str) -> str:
    lang = item.get("lang", DEFAULT_LANG)
    if lang not in KNOWN_LANGUAGES:
        raise ConfigError(tr("{0}.lang must be one of {1}, got {2}").format(where, ', '.join(KNOWN_LANGUAGES), lang))
    return lang


def _banned_target(item: dict, form: str, value: str) -> tuple[str, str]:
    name = value
    pattern = ""
    if form == "api":
        if not API_PATTERN.fullmatch(value):
            raise ConfigError(tr("Invalid [[banned]] dotted API name: {0}").format(value))
    elif form == "command":
        if not COMMAND_PATTERN.fullmatch(value):
            raise ConfigError(tr("[[banned]] command must be a name or path, got {0}").format(value))
    elif form == "import":
        if not MODULE_PATTERN.fullmatch(value):
            raise ConfigError(tr("[[banned]] import must be a module or path, got {0}").format(value))
    elif form == "call":
        if not JS_CALL_PATTERN.fullmatch(value):
            raise ConfigError(tr("Invalid [[banned]] dotted call name: {0}").format(value))
    else:
        pattern = value
        name = _string(item, "name", f"[[banned]] {value}")
        if not NAME_PATTERN.fullmatch(name):
            raise ConfigError(tr("[[banned]] name supports letters, digits, underscores, dots and hyphens, got {0}").format(name))
    return name, pattern


def _banned(item: dict) -> BannedApi:
    forms = [form for form in FORM_LANGUAGES if form in item]
    if len(forms) != 1:
        found = tr(", ").join(forms) if forms else tr("none supplied")
        raise ConfigError(tr("[[banned]] requires exactly one of {0}, got {1}").format(tr(', ').join(FORM_LANGUAGES), found))
    form = forms[0]
    value = _string(item, form, "[[banned]]")
    lang = _lang(item, f"[[banned]] {value}")
    if lang not in FORM_LANGUAGES[form]:
        allowed = tr(" or ").join(FORM_LANGUAGES[form])
        raise ConfigError(tr("[[banned]] {0}.{1} requires lang = {2}, got {3}").format(value, form, allowed, lang))
    name, pattern = _banned_target(item, form, value)
    why, instead = _advice_fields(item, f"[[banned]] {name}")
    syntax = item.get("syntax", "")
    if syntax and (syntax != "typescript" or lang != "js" or form != "pattern"):
        raise ConfigError(tr("TypeScript syntax requires a JS/TS pattern rule"))
    extra = {"pattern": {"name", "syntax"}, "import": {"names"}}.get(form, set())
    _known(item, {form, "why", "instead", "paths", "except_paths", "lang", "bad", "good", "example_extension"} | extra, "[[banned]]")
    names = _strings(item, "names", (), f"[[banned]] {name}")
    for imported in names:
        if not IDENTIFIER_PATTERN.fullmatch(imported):
            raise ConfigError(tr("[[banned]] {0} contains invalid identifiers in names: {1}").format(name, imported))
    return BannedApi(
        api=name,
        why=why,
        instead=instead,
        paths=_strings(item, "paths", (), f"[[banned]] {name}"),
        except_paths=_strings(item, "except_paths", (), f"[[banned]] {name}"),
        lang=lang,
        form=form,
        pattern=pattern,
        names=names,
        bad=_example(item, "bad", f"[[banned]] {name}"),
        good=_example(item, "good", f"[[banned]] {name}"),
        example_extension=_example_extension(item, lang, f"[[banned]] {name}"),
        syntax=_string(item, "syntax", f"[[banned]] {name}") if "syntax" in item else "",
    )


def _boundary(item: dict) -> Boundary:
    source = _string(item, "source", "[[boundary]]")
    why, instead = _advice_fields(item, f"[[boundary]] {source}")
    _known(item, {"source", "forbidden", "why", "instead", "lang", "bad", "good", "example_extension"}, "[[boundary]]")
    forbidden = _strings(item, "forbidden", (), f"[[boundary]] {source}")
    if not forbidden:
        raise ConfigError(tr("[[boundary]] {0} requires forbidden").format(source))
    lang = _lang(item, f"[[boundary]] {source}")
    if lang not in BOUNDARY_LANGUAGES:
        raise ConfigError(tr("[[boundary]] {0} does not support {1}. Choose {2}").format(source, lang, ', '.join(BOUNDARY_LANGUAGES)))
    where = f"[[boundary]] {source}"
    return Boundary(
        source=source,
        forbidden=forbidden,
        why=why,
        instead=instead,
        lang=lang,
        bad=_example(item, "bad", where),
        good=_example(item, "good", where),
        example_extension=_example_extension(item, lang, where),
    )


def _guidance(item: dict) -> Guidance:
    _known(item, {"rule", "instead"}, "[[guidance]]")
    rule = _string(item, "rule", "[[guidance]]")
    if ":" not in rule:
        raise ConfigError(tr("[[guidance]] requires a rule or prefix such as ruff:BLE001, got {0}").format(rule))
    return Guidance(rule=rule, instead=_string(item, "instead", f"[[guidance]] {rule}"))


def _command(item: dict) -> Command:
    _known(item, {"name", "run", "gates", "timeout", "files", "feature", "verify", "pytest_batch", "pytest_select",
                  "defer_to_commit"}, "[[command]]")
    name = _string(item, "name", "[[command]]")
    gates = _strings(item, "gates", DEFAULT_COMMAND_GATES, f"[[command]] {name}")
    unknown = sorted(set(gates) - set(GATES))
    if unknown:
        raise ConfigError(tr("[[command]] {0} gates must be among {1}, got {2}").format(name, ', '.join(GATES), ', '.join(unknown)))
    timeout = item.get("timeout", DEFAULT_COMMAND_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
        raise ConfigError(tr("[[command]] {0} timeout must be positive whole seconds").format(name))
    files = _strings(item, "files", (), f"[[command]] {name}")
    verify = _flag(item, "verify", False, f"[[command]] {name}")
    if verify and not files:
        raise ConfigError(tr("[[command]] {0} requires files when verify is true").format(name))
    deferred = _flag(item, "defer_to_commit", False, f"[[command]] {name}")
    if deferred and (not verify or set(gates) != {"commit", "ci"}):
        raise ConfigError(tr("[[command]] {0}: defer_to_commit requires verify and commit and ci gates").format(name))
    feature = item.get("feature", "")
    if not isinstance(feature, str):
        raise ConfigError(tr("[[command]] {0} feature must be a string").format(name))
    return Command(
        name=name,
        run=_string(item, "run", f"[[command]] {name}"),
        gates=gates,
        timeout=timeout,
        files=files,
        feature=feature,
        verify=verify,
        pytest_select=_flag(item, "pytest_select", False, f"[[command]] {name}") if "pytest_select" in item else None,
        pytest_batch=_string(item, "pytest_batch", f"[[command]] {name}") if "pytest_batch" in item else "",
        defer_to_commit=deferred,
    )


def _frozen(item: dict) -> Frozen:
    where = "[[frozen]]"
    _known(item, {"paths", "why", "instead", "until"}, where)
    paths = _strings(item, "paths", (), where)
    if not paths or any(not path or any(part in {"", ".", ".."} for part in path.split("/")) or "\\" in path for path in paths):
        raise ConfigError(tr("{0} paths must be a nonempty list of relative project paths").format(where))
    why, instead = _advice_fields(item, where)
    until = item.get("until")
    if isinstance(until, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", until):
        try:
            until = date.fromisoformat(until)
        except ValueError as error:
            raise ConfigError(tr("Invalid {0} until date: {1}").format(where, until)) from error
    if until is not None and type(until) is not date:
        raise ConfigError(tr("{0} until must be a YYYY-MM-DD date").format(where))
    return Frozen(tuple(dict.fromkeys(paths)), why, instead, until)


def _loosened(item: dict) -> Loosened:
    where = "[[loosened]]"
    _known(item, {"what", "why", "date"}, where)
    value = item.get("date")
    recorded = value.isoformat() if type(value) is date else _string(item, "date", where)
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", recorded):
        raise ConfigError(tr("{0} date must use YYYY-MM-DD").format(where))
    try:
        date.fromisoformat(recorded)
    except ValueError as error:
        raise ConfigError(tr("Invalid {0} date: {1}").format(where, recorded)) from error
    return Loosened(what=_string(item, "what", where), why=_string(item, "why", where), date=recorded)


PRESET_PREFIX = "preset:"
PRESET_DIR = Path(__file__).parent / "presets"


@dataclass(frozen=True)
class Shared:
    ref: str
    digest: str
    banned: tuple[BannedApi, ...]
    boundaries: tuple[Boundary, ...]
    guidance: tuple[Guidance, ...]


def shared_path(ref: str, root: Path) -> Path:
    if ref.startswith(PRESET_PREFIX):
        name = ref[len(PRESET_PREFIX):]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise ConfigError(tr("Invalid preset: {0}").format(ref))
        return PRESET_DIR / f"{name}.toml"
    path = Path(ref).expanduser()
    return path if path.is_absolute() else root / path


SharedReader = Callable[[str, Path], Optional[str]]


def repo_relative(ref: str, root: Path) -> str | None:
    if ref.startswith(PRESET_PREFIX):
        return None
    try:
        return shared_path(ref, root).resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


def _read_shared(ref: str, root: Path) -> str | None:
    path = shared_path(ref, root)
    return path.read_text(encoding="utf-8") if path.is_file() else None


def _shared(ref: str, root: Path, languages: tuple[str, ...], reader: SharedReader | None = None) -> Shared:
    text = (reader or _read_shared)(ref, root)
    if text is None:
        raise ConfigError(
            tr("Missing extends entry {0} ({1}). Use preset:NAME or a relative or absolute path.").format(ref, shared_path(ref, root))
        )
    return parse_shared(text, ref, languages)


def parse_shared(text: str, ref: str, languages: tuple[str, ...]) -> Shared:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(tr("Cannot parse shared rules {0}: {1}").format(ref, error)) from error
    _known(data, {"banned", "boundary", "guidance"}, tr("Shared rules {0}").format(ref))
    banned = tuple(replace(_banned(item), origin=ref) for item in _tables(data, "banned"))
    boundaries = tuple(replace(_boundary(item), origin=ref) for item in _tables(data, "boundary"))
    return Shared(
        ref=ref,
        digest=hashlib.sha1(text.encode("utf-8")).hexdigest()[:12],
        banned=tuple(item for item in banned if item.lang in languages),
        boundaries=tuple(item for item in boundaries if item.lang in languages),
        guidance=tuple(_guidance(item) for item in _tables(data, "guidance")),
    )


def _mypy(table: dict, paths: tuple[str, ...], languages: tuple[str, ...]) -> Mypy:
    where = "[mypy]"
    _known(table, {"enabled", "command", "targets", "gates", "timeout"}, where)
    enabled = _flag(table, "enabled", False, where)
    if enabled and "python" not in languages:
        raise ConfigError(tr("[mypy] requires python in languages"))
    command: tuple[str, ...] = ()
    if "command" in table:
        try:
            command = tuple(shlex.split(_string(table, "command", where)))
        except ValueError as error:
            raise ConfigError(tr("Cannot parse [mypy] command: {0}").format(error)) from error
        if not command or not command[0]:
            raise ConfigError(tr("[mypy] command requires an executable"))
    targets = _strings(table, "targets", paths, where)
    valid_targets = targets and all(value.strip() and not Path(value).is_absolute() and ".." not in Path(value).parts for value in targets)
    if (enabled or "targets" in table) and not valid_targets:
        raise ConfigError(tr("[mypy] targets must be relative project paths"))
    gates = _strings(table, "gates", DEFAULT_COMMAND_GATES, where)
    if not gates or set(gates) - set(GATES):
        raise ConfigError(tr("[mypy] needs at least one gate from {0}").format(', '.join(GATES)))
    timeout = table.get("timeout", 300)
    if type(timeout) is not int or timeout < 1:
        raise ConfigError(tr("[mypy] timeout must be positive whole seconds"))
    return Mypy(enabled, command, tuple(Path(value).as_posix() for value in targets), gates, timeout, targets_from_paths="targets" not in table)


def _tsc(table: dict, languages: tuple[str, ...]) -> TscConfig:
    where = "[tsc]"
    defaults = TscConfig()
    _known(table, {"enabled", "command", "project", "gates", "timeout"}, where)
    enabled = _flag(table, "enabled", False, where)
    if enabled and "js" not in languages:
        raise ConfigError(tr("[tsc] requires js in languages"))
    command = _strings(table, "command", (), where)
    if "command" in table and (not command or not command[0].strip() or any("\0" in part for part in command)):
        raise ConfigError(tr("[tsc] command has invalid arguments or no executable"))
    project = Path(_string(table, "project", where) if "project" in table else defaults.project)
    if project.is_absolute() or ".." in project.parts or not project.name or "\0" in str(project):
        raise ConfigError(tr("[tsc] project must be a relative project path"))
    gates = _strings(table, "gates", defaults.gates, where)
    if not gates or set(gates) - set(GATES):
        raise ConfigError(tr("[tsc] needs at least one gate from {0}").format(', '.join(GATES)))
    timeout = table.get("timeout", defaults.timeout)
    if type(timeout) is not int or timeout < 1:
        raise ConfigError(tr("[tsc] timeout must be positive whole seconds"))
    return TscConfig(enabled, command, project.as_posix(), gates, timeout)


def _docs(table: dict) -> Docs:
    where = "[docs]"
    defaults = Docs()
    _known(table, {"enabled", "paths", "exclude", "absolute"}, where)
    enabled = _flag(table, "enabled", defaults.enabled, where)
    paths = _strings(table, "paths", defaults.paths, where)
    exclude = _strings(table, "exclude", defaults.exclude, where)
    if not paths or any(not path.strip() or Path(path).is_absolute() or ".." in Path(path).parts for path in (*paths, *exclude)):
        raise ConfigError(tr("[docs] paths and exclude must be relative project paths. Supply at least one path."))
    absolute = table.get("absolute", defaults.absolute)
    if absolute not in ("resolve", "ban"):
        raise ConfigError(tr("[docs] absolute must be resolve or ban"))
    return Docs(enabled, tuple(Path(path).as_posix() for path in paths), tuple(Path(path).as_posix() for path in exclude), absolute)


def _dependency_roots(data: dict) -> tuple[DependencyRoot, ...] | None:
    if "dependency_root" not in data:
        return None
    where = "[[dependency_root]]"
    roots: list[DependencyRoot] = []
    for item in _tables(data, "dependency_root"):
        _known(item, {"path", "manager", "args"}, where)
        path = Path(_string(item, "path", where))
        if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
            raise ConfigError(tr("{0} path must be inside the repository: {1}").format(where, path))
        manager = _string(item, "manager", where)
        if manager not in {"pip", "uv", "pnpm", "npm", "script"}:
            raise ConfigError(tr("{0} unsupported manager: {1}").format(where, manager))
        args = _strings(item, "args", (), where)
        if manager == "script" and not args:
            raise ConfigError(tr("{0} script needs arguments in args").format(where))
        if any(old.path == path.as_posix() and old.manager == manager for old in roots):
            raise ConfigError(tr("Duplicate {0}: {1} {2}").format(where, path, manager))
        roots.append(DependencyRoot(path.as_posix(), manager, args))
    return tuple(roots)


def _git_workflow(table: dict) -> GitWorkflow:
    where = "[git_workflow]"
    _known(table, {"mode", "remote", "base", "changed_checks"}, where)
    changed_checks = table.get("changed_checks", False)
    if not isinstance(changed_checks, bool):
        raise ConfigError(tr("{0} changed_checks must be boolean.").format(where))
    mode = table.get("mode", "off")
    if mode not in ("off", "local", "pr"):
        raise ConfigError(tr("{0} mode must be off, local or pr.").format(where))
    remote = _string(table, "remote", where) if "remote" in table else "origin"
    base = _string(table, "base", where) if "base" in table else "main"
    for key, value in (("remote", remote), ("base", base)):
        if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", value) or ".." in value or value.endswith(".")
                or any(not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/"))):
            raise ConfigError(tr("Unsupported Git name for {0} {1}: {2}").format(where, key, value))
    return GitWorkflow(mode, remote, base, changed_checks)


def _development_plans(table: dict) -> DevelopmentPlans | None:
    where = "[development_plans]"
    _known(table, {"enabled", "directory", "git_tracked"}, where)
    directory = _string(table, "directory", where) if "directory" in table else DevelopmentPlans().directory
    parts = directory.split("/")
    if any(part in (".", "..") or part.lower() == ".git" or part != part.strip()
           or not re.fullmatch(r"[\w .-]+", part) for part in parts):
        raise ConfigError(tr("{0} directory must be a relative project path: {1}").format(where, directory))
    tracked = _flag(table, "git_tracked", False, where)
    return DevelopmentPlans(directory, tracked) if _flag(table, "enabled", True, where) else None


def _languages(data: dict) -> tuple[str, ...]:
    languages = _strings(data, "languages", KNOWN_LANGUAGES, CONFIG_NAME)
    unknown = sorted(set(languages) - set(KNOWN_LANGUAGES))
    if unknown:
        raise ConfigError(tr("Choose languages from {0}, got {1}").format(', '.join(KNOWN_LANGUAGES), ', '.join(unknown)))
    if not languages or len(set(languages)) != len(languages):
        raise ConfigError(tr("Choose at least one language without duplicates"))
    return languages


def _local_rules(
    data: dict, languages: tuple[str, ...],
) -> tuple[tuple[BannedApi, ...], tuple[Boundary, ...], tuple[Guidance, ...]]:
    banned = tuple(_banned(item) for item in _tables(data, "banned"))
    boundaries = tuple(_boundary(item) for item in _tables(data, "boundary"))
    guidance = tuple(_guidance(item) for item in _tables(data, "guidance"))
    rules_with_language: tuple[BannedApi | Boundary, ...] = (*banned, *boundaries)
    for item in rules_with_language:
        if item.lang not in languages:
            name = item.api if isinstance(item, BannedApi) else item.source
            raise ConfigError(tr("Rule {0} uses disabled language {1}").format(name, item.lang))
    return banned, boundaries, guidance


def _merge_rules(
    shared: list[Shared], banned: tuple[BannedApi, ...], boundaries: tuple[Boundary, ...], guidance: tuple[Guidance, ...],
) -> tuple[tuple[BannedApi, ...], tuple[Boundary, ...], tuple[Guidance, ...]]:
    banned_by_scope: dict[tuple, BannedApi] = {}
    boundaries_by_scope: dict[tuple, Boundary] = {}
    guidance_by_rule: dict[str, Guidance] = {}
    for part in shared:
        for item in part.banned:
            banned_by_scope.setdefault(item.scope, item)
        for boundary in part.boundaries:
            boundaries_by_scope.setdefault(boundary.scope, boundary)
        for guide in part.guidance:
            guidance_by_rule.setdefault(guide.rule, guide)
    own_banned = {item.scope for item in banned}
    own_boundaries = {item.scope for item in boundaries}
    own_guidance = {item.rule for item in guidance}
    return (
        (*(item for item in banned_by_scope.values() if item.scope not in own_banned), *banned),
        (*(item for item in boundaries_by_scope.values() if item.scope not in own_boundaries), *boundaries),
        (*(item for key, item in guidance_by_rule.items() if key not in own_guidance), *guidance),
    )


def _commands(data: dict) -> tuple[Command, ...]:
    commands = tuple(_command(item) for item in _tables(data, "command"))
    names: dict[str, Command] = {}
    for command in commands:
        if command.name in names:
            raise ConfigError(tr("Duplicate [[command]] name: {0}").format(command.name))
        names[command.name] = command
    for command in commands:
        if not command.pytest_batch:
            continue
        suite = names.get(command.pytest_batch)
        if not suite or suite.pytest_batch or suite.run != pytest_batch.INVOCATION or not pytest_batch.selectors(command.run):
            raise ConfigError(tr("[[command]] {0} pytest_batch must reference a suite without arguments. Members may only select test files.").format(command.name))
    return commands


def _on_edit(hook: dict) -> str:
    mode = hook.get("on_edit", "hard")
    if isinstance(mode, bool):
        return "hard" if mode else "off"
    if mode not in ON_EDIT_MODES:
        raise ConfigError(tr("[hook] on_edit must be one of {0}, got {1}").format(', '.join(ON_EDIT_MODES), mode))
    return mode


def parse_config(text: str, root: Path, reader: SharedReader | None = None) -> Config:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(tr("Cannot parse {0}: {1}").format(CONFIG_NAME, error)) from error
    _known(
        data,
        {
            "paths",
            "exclude",
            "source_roots",
            "languages",
            "rules",
            "ruff",
            "mypy",
            "tsc",
            "docs",
            "shellcheck",
            "hook",
            "git_workflow",
            "development_plans",
            "dependency_root",
            "banned",
            "boundary",
            "frozen",
            "guidance",
            "command",
            "loosened",
            "extends",
            "init",
        },
        CONFIG_NAME,
    )
    rules = _table(data, "rules")
    ruff = _table(data, "ruff")
    shellcheck = _table(data, "shellcheck")
    hook = _table(data, "hook")
    _known(rules, {"comment_ban", "no_suppression", "allow_comment_patterns", "docstrings", "comment_exclude", "import_cycles"}, "[rules]")
    cycles = rules.get("import_cycles", "off")
    if cycles not in ("off", "on"):
        raise ConfigError(tr("[rules] import_cycles must be off or on"))
    _known(ruff, {"enabled", "select", "extend_select"}, "[ruff]")
    _known(shellcheck, {"enabled", "severity", "enable"}, "[shellcheck]")
    init = _table(data, "init")
    _known(init, {"skip_commands", "commit_msg", "agents", "generate_ci"}, "[init]")
    init_agents = _strings(init, "agents", (), "[init]") if "agents" in init else None
    if init_agents is not None and (set(init_agents) - {"claude", "codex"} or len(set(init_agents)) != len(init_agents)):
        raise ConfigError(tr("[init] agents must be unique and limited to claude or codex."))
    _known(hook, {"autofix", "receipt", "on_edit"}, "[hook]")
    receipt = hook.get("receipt", "changes")
    if receipt not in RECEIPT_MODES:
        raise ConfigError(tr("[hook] receipt must be one of {0}, got {1}").format(', '.join(RECEIPT_MODES), receipt))
    severity = shellcheck.get("severity", DEFAULT_SHELLCHECK_SEVERITY)
    if severity not in SHELLCHECK_SEVERITIES:
        raise ConfigError(tr("[shellcheck] severity must be one of {0}, got {1}").format(', '.join(SHELLCHECK_SEVERITIES), severity))
    chosen = ruff.get("select", DEFAULT_RUFF_SELECT)
    select = None if chosen == "repo" else _strings({"select": chosen}, "select", (), "[ruff]")
    patterns = _strings(rules, "allow_comment_patterns", (), "[rules]")
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as error:
            raise ConfigError(tr("Bad [rules] allow_comment_patterns expression: {0} ({1})").format(pattern, error)) from error
    docstrings = rules.get("docstrings", "allow")
    if docstrings not in DOCSTRING_MODES:
        raise ConfigError(tr("[rules] docstrings must be one of {0}, got {1}").format(', '.join(DOCSTRING_MODES), docstrings))
    languages = _languages(data)
    local_rules = _local_rules(data, languages)
    extends = _strings(data, "extends", (), CONFIG_NAME)
    shared = [_shared(ref, root, languages, reader) for ref in extends]
    banned, boundaries, guidance = _merge_rules(shared, *local_rules)
    paths = _strings(data, "paths", (".",), CONFIG_NAME)
    commands = _commands(data)
    return Config(
        root=root,
        paths=paths,
        import_cycles=cycles == "on",
        frozen=tuple(_frozen(item) for item in _tables(data, "frozen")),
        mypy=_mypy(_table(data, "mypy"), paths, languages),
        tsc=_tsc(_table(data, "tsc"), languages),
        docs=_docs(_table(data, "docs")),
        dependency_roots=_dependency_roots(data),
        git_workflow=_git_workflow(_table(data, "git_workflow")),
        development_plans=_development_plans(_table(data, "development_plans")) if "development_plans" in data else None,
        exclude=_strings(data, "exclude", (), CONFIG_NAME),
        source_roots=tuple(root.strip("/").removeprefix("./") or "." for root in _strings(data, "source_roots", ("src", "."), CONFIG_NAME)),
        languages=languages,
        comment_ban=_flag(rules, "comment_ban", True, "[rules]"),
        no_suppression=_flag(rules, "no_suppression", True, "[rules]"),
        allow_comment_patterns=patterns,
        docstrings=docstrings,
        ruff_enabled=_flag(ruff, "enabled", True, "[ruff]"),
        ruff_extend_select=_strings(ruff, "extend_select", (), "[ruff]"),
        ruff_select=select,
        shellcheck_enabled=_flag(shellcheck, "enabled", True, "[shellcheck]"),
        shellcheck_severity=severity,
        shellcheck_enable=_strings(shellcheck, "enable", (), "[shellcheck]"),
        init_skip_commands=_strings(init, "skip_commands", (), "[init]"),
        init_commit_msg=_flag(init, "commit_msg", False, "[init]") if "commit_msg" in init else None,
        init_agents=init_agents,
        init_generate_ci=_flag(init, "generate_ci", True, "[init]"),
        comment_exclude=_strings(rules, "comment_exclude", (), "[rules]"),
        hook_autofix=_flag(hook, "autofix", False, "[hook]"),
        hook_receipt=receipt,
        hook_on_edit=_on_edit(hook),
        banned=banned,
        boundaries=boundaries,
        guidance=guidance,
        commands=commands,
        loosened=tuple(_loosened(item) for item in _tables(data, "loosened")),
        extends=extends,
        shared_digests=tuple((part.ref, part.digest) for part in shared),
    )


def load_config(root: Path, *, reader: SharedReader | None = None) -> Config:
    root = root.resolve()
    path = root / CONFIG_NAME
    if not path.is_file():
        raise ConfigError(tr("Missing {1} in {0}. Run vibe-engine init.").format(root, CONFIG_NAME))
    return parse_config(path.read_text(encoding="utf-8"), root, reader)


def find_root(start: Path) -> Path | None:
    start = start.resolve()
    for candidate in (start, *start.parents):
        if (candidate / CONFIG_NAME).is_file():
            return candidate
    return None
