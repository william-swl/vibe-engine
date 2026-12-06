from __future__ import annotations

import json
import posixpath
from dataclasses import dataclass, field

from .config import Config, under
from .files import find_named

MAX_EXTENDS = 5
EXTENSIONS = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", "/index.ts", "/index.tsx", "/index.js", "/index.jsx", "/index.mjs", "/index.cjs", "/index.mts", "/index.cts")


_TS_EXTENSIONS = {
    ".js": (".ts", ".tsx", ".d.ts"),
    ".jsx": (".tsx",),
    ".mjs": (".mts", ".d.mts"),
    ".cjs": (".cts", ".d.cts"),
}


def ts_extension_targets(path: str) -> list[str]:
    stem, extension = posixpath.splitext(path)
    return [stem + suffix for suffix in _TS_EXTENSIONS.get(extension, ())]


def loads_jsonc(text: str) -> dict:
    out = []
    index = 0
    length = len(text)
    comma: int | None = None
    while index < length:
        char = text[index]
        if char == '"':
            end = index + 1
            while end < length and text[end] != '"':
                end += 2 if text[end] == "\\" else 1
            out.append(text[index : end + 1])
            comma = None
            index = end + 1
        elif text.startswith("//", index):
            while index < length and text[index] != "\n":
                index += 1
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            index = length if end == -1 else end + 2
        else:
            if char in "}]" and comma is not None:
                del out[comma]
            if not char.isspace():
                comma = len(out) if char == "," else None
            out.append(char)
            index += 1
    loaded = json.loads("".join(out))
    return loaded if isinstance(loaded, dict) else {}


@dataclass
class Aliases:
    base: str | None = None
    paths: dict[str, list[str]] = field(default_factory=dict)
    paths_dir: str = "."


def _join(folder: str, target: str) -> str:
    return posixpath.normpath(posixpath.join(folder, target))


def _in_repo(path: str) -> bool:
    return not posixpath.isabs(path) and path != ".." and not path.startswith("../")


def _alias_pattern(spec: str, paths: dict[str, list[str]]) -> tuple[str, str, str] | None:
    if spec in paths and "*" not in spec:
        return spec, "", spec
    best = None
    for pattern in paths:
        prefix, star, suffix = pattern.partition("*")
        matched = spec.startswith(prefix) and spec.endswith(suffix) and len(spec) >= len(prefix) + len(suffix)
        if star and matched and (best is None or len(prefix) > len(best[0])):
            best = (prefix, suffix, pattern)
    return best


def _export_entries(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [entry for item in value for entry in _export_entries(item)]
    if isinstance(value, dict):
        if "." in value:
            return _export_entries(value["."])
        return [entry for condition, item in value.items() if condition in {"import", "require", "node", "default", "browser"} for entry in _export_entries(item)]
    return []


class Resolver:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.root = config.root
        self.packages: dict[str, str] = {}
        self.package_entries: dict[str, tuple[str, ...]] = {}
        self._tsconfigs: dict[str, Aliases | None] = {}
        for rel in find_named(config, ("package.json",), js=True):
            try:
                manifest = json.loads((self.root / rel).read_text(encoding="utf-8-sig"))
                name = manifest.get("name")
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(name, str) and name and name not in self.packages:
                folder = posixpath.dirname(rel) or "."
                self.packages[name] = folder
                entries = (*_export_entries(manifest.get("exports")), manifest.get("module"), manifest.get("main"))
                paths = (_join(folder, entry) for entry in entries if isinstance(entry, str) and entry)
                self.package_entries[folder] = tuple(path for path in paths if _in_repo(path) and under(path, folder))

    def graph_targets(self, spec: str, rel: str) -> list[str]:
        targets = self.targets(spec, rel)
        folder = self.packages.get(spec)
        resolved: list[str] = []
        for target in targets:
            if target == folder:
                resolved.extend(self.package_entries.get(folder, ()))
            resolved.append("index" if target == "." else target)
        return resolved

    def workspace_path(self, entry: str) -> str | None:
        if entry in self.packages:
            return self.packages[entry]
        for name in sorted(self.packages, key=len, reverse=True):
            if entry.startswith(name + "/"):
                return _join(self.packages[name], entry[len(name) + 1 :])
        return None

    def directory(self, entry: str) -> str:
        return self.workspace_path(entry) or entry.strip("/").removeprefix("./") or "."

    def _load(self, rel: str, depth: int = 0) -> Aliases:
        merged = Aliases()
        try:
            data = loads_jsonc((self.root / rel).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return merged
        folder = posixpath.dirname(rel) or "."
        parents = data.get("extends", [])
        for parent in [parents] if isinstance(parents, str) else parents if isinstance(parents, list) else []:
            if isinstance(parent, str) and parent.startswith(".") and depth < MAX_EXTENDS:
                target = _join(folder, parent if parent.endswith(".json") else parent + ".json")
                loaded = self._load(target, depth + 1)
                if loaded.base is not None:
                    merged.base = loaded.base
                if loaded.paths:
                    merged.paths, merged.paths_dir = loaded.paths, loaded.paths_dir
        options = data.get("compilerOptions")
        if isinstance(options, dict):
            if isinstance(options.get("baseUrl"), str):
                merged.base = _join(folder, options["baseUrl"])
            if isinstance(options.get("paths"), dict):
                merged.paths = {
                    key: [item for item in value if isinstance(item, str)]
                    for key, value in options["paths"].items()
                    if isinstance(value, list)
                }
                merged.paths_dir = folder
        return merged

    def aliases(self, rel: str) -> Aliases | None:
        folder = posixpath.dirname(rel) or "."
        while True:
            if folder not in self._tsconfigs:
                candidate = posixpath.join(folder, "tsconfig.json") if folder != "." else "tsconfig.json"
                self._tsconfigs[folder] = self._load(candidate) if (self.root / candidate).is_file() else None
            if self._tsconfigs[folder] is not None:
                return self._tsconfigs[folder]
            if folder == ".":
                return None
            folder = posixpath.dirname(folder) or "."

    def _exists(self, path: str) -> bool:
        return (
            any((self.root / (path + suffix)).is_file() for suffix in EXTENSIONS)
            or any((self.root / target).is_file() for target in ts_extension_targets(path))
            or (self.root / path).is_dir()
        )

    def targets(self, spec: str, rel: str) -> list[str]:
        if spec.startswith("."):
            path = _join(posixpath.dirname(rel) or ".", spec)
            return [path] if _in_repo(path) else []
        found: list[str] = []
        aliases = self.aliases(rel)
        if aliases is not None:
            best = _alias_pattern(spec, aliases.paths)
            if best is not None:
                prefix, suffix, pattern = best
                captured = spec[len(prefix) : len(spec) - len(suffix)] if "*" in pattern else ""
                base = aliases.base if aliases.base is not None else aliases.paths_dir
                found += [_join(base, target.replace("*", captured)) for target in aliases.paths[pattern]]
            elif aliases.base is not None:
                path = _join(aliases.base, spec)
                if _in_repo(path) and self._exists(path):
                    found.append(path)
        workspace = self.workspace_path(spec)
        if workspace is not None:
            found.append(workspace)
        return [path for path in found if _in_repo(path)]


def crosses(resolver: Resolver, spec: str, rel: str, forbidden: str) -> bool:
    if not spec.startswith(".") and (spec == forbidden or spec.startswith(forbidden + "/")):
        return True
    folder = resolver.directory(forbidden)
    return any(under(path, folder) for path in resolver.targets(spec, rel))


def inside(resolver: Resolver, rel: str, source: str) -> bool:
    return under(rel, resolver.directory(source))
