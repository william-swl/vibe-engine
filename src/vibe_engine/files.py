from __future__ import annotations

import os
import stat
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path

from .messages import tr
from .config import CONFIG_NAME, GENERATED_SUFFIXES, JS_BUILD_DIRS, LANGUAGE_EXTENSIONS, SKIP_DIRS, Config, ConfigError, language_of


def _skipped(name: str, *, js: bool = False) -> bool:
    return name in SKIP_DIRS or name.endswith(".egg-info") or (js and name in JS_BUILD_DIRS)


def git(
    root: Path, *args: str, env: dict[str, str] | None = None, stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    command = ["git", *args]
    try:
        return subprocess.run(command, cwd=root, env=env, input=stdin, capture_output=True,
                              encoding="utf-8", errors="surrogateescape", check=False)
    except OSError as error:
        return subprocess.CompletedProcess(command, 127, "", tr("Git could not start: {0}").format(error))


def git_root(folder: Path) -> Path | None:
    result = git(folder, "rev-parse", "--show-toplevel")
    return Path(result.stdout.removesuffix("\n")).resolve() if result.returncode == 0 and result.stdout else None


def init_root(folder: Path) -> Path:
    top = git_root(folder)
    for candidate in (folder, *folder.parents):
        if candidate == top or (candidate / CONFIG_NAME).is_file() or (candidate / ".git").exists():
            return candidate
    return folder


def project_path(root: Path, value: str) -> str:
    if not value.strip():
        raise ConfigError(tr("--path cannot be blank."))
    cwd = Path.cwd()
    explicit = value in {".", ".."} or value.startswith(("./", "../"))
    target = (cwd if explicit else root) / value
    try:
        relative = target.resolve().relative_to(root)
        if not explicit and not Path(value).is_absolute() and cwd != root and cwd.is_relative_to(root):
            local = cwd / value
            if local.exists() and target.exists() and local.resolve() != target.resolve():
                raise ConfigError(tr("Ambiguous path: {0}\n  ./{1}\n  {2}").format(value, value, target))
    except (OSError, RuntimeError, ValueError) as error:
        raise ConfigError(tr("Path outside project: {0}").format(value)) from error
    return relative.as_posix()


def in_work_tree(root: Path) -> bool:
    located = git(root, "rev-parse", "--show-toplevel")
    if located.returncode != 0 or not located.stdout.strip():
        return False
    top = os.path.realpath(located.stdout.strip())
    here = os.path.realpath(root)
    if here == top:
        return True
    if not here.startswith(top + os.sep):
        return False
    ignored = git(root, "check-ignore", "-q", ".")
    return ignored.returncode == 1


def _git_files(root: Path, *patterns: str) -> list[str] | None:
    if not in_work_tree(root):
        return None
    listing = git(root, "ls-files", "-co", "--exclude-standard", "-z", "--", *patterns)
    if listing.returncode:
        return None
    return sorted({name for name in listing.stdout.split("\0") if name})


def _source_files(config: Config, extensions: tuple[str, ...]) -> list[str] | None:
    if config.staged_paths is not None:
        return [name for name in config.staged_paths if name.endswith(extensions) and (config.root / name).is_file()]
    listed = _git_files(config.root, *(f"*{ext}" for ext in extensions))
    return None if listed is None else [name for name in listed if (config.root / name).is_file()]


def _walk(root: Path, extensions: tuple[str, ...]) -> list[str]:
    found = []
    for folder, folders, names in os.walk(root):
        folders[:] = [name for name in folders if not _skipped(name)]
        for name in names:
            if name.endswith(extensions):
                found.append(Path(folder, name).relative_to(root).as_posix())
    return found


def discover(config: Config) -> dict[str, list[str]]:
    extensions = tuple(ext for name in config.languages for ext in LANGUAGE_EXTENSIONS[name])
    listed = _source_files(config, extensions)
    if listed is None:
        listed = _walk(config.root, extensions)
    found: dict[str, list[str]] = {name: [] for name in config.languages}
    for rel in sorted(listed):
        language = language_of(rel)
        if language is None or language not in found or not config.in_paths(rel):
            continue
        if not rel.endswith(GENERATED_SUFFIXES) and not any(_skipped(part, js=language == "js") for part in rel.split("/")[:-1]):
            found[language].append(rel)
    return found


def python_inputs(config: Config, extensions: tuple[str, ...] = (".py", ".pyi")) -> list[str]:
    listed = _source_files(config, extensions)
    if listed is None:
        listed = _walk(config.root, extensions)
    return [rel for rel in listed if not any(_skipped(part) for part in rel.split("/")[:-1])]


def python_stubs(config: Config) -> list[str]:
    return [rel for rel in python_inputs(config, (".pyi",)) if config.in_paths(rel)]


def find_named(config: Config, names: tuple[str, ...], *, js: bool = False) -> list[str]:
    patterns = tuple(pattern for name in names for pattern in (name, f"*/{name}"))
    listed = list(config.staged_paths) if config.staged_paths is not None else _git_files(config.root, *patterns)
    if listed is None:
        listed = []
        for folder, folders, filenames in os.walk(config.root):
            folders[:] = [item for item in folders if not _skipped(item, js=js)]
            listed += [Path(folder, name).relative_to(config.root).as_posix() for name in filenames if name in names]
    return sorted(
        rel
        for rel in listed
        if rel.split("/")[-1] in names and not any(_skipped(part, js=js) for part in rel.split("/")[:-1])
    )


def all_files(root: Path, staged_paths: tuple[str, ...] | None = None) -> list[str]:
    if staged_paths is not None:
        return [name for name in staged_paths if (root / name).is_file()]
    listed = _git_files(root)
    if listed is not None:
        return [name for name in listed if (root / name).is_file()]
    return sorted(_walk(root, ("",)))


def write_atomic(path: Path, text: str | bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        scratch = Path(directory) / path.name
        scratch.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
        if mode is None:
            with suppress(FileNotFoundError):
                mode = stat.S_IMODE(path.stat().st_mode)
        if mode is not None:
            scratch.chmod(mode)
        os.replace(scratch, path)
