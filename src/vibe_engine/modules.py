from __future__ import annotations

from .config import under


def module_name(rel: str, source_roots: tuple[str, ...]) -> tuple[str, str]:
    inner = rel
    for root in source_roots:
        prefix = root.strip("/")
        if prefix in ("", "."):
            break
        if under(rel, prefix):
            inner = rel[len(prefix) + 1 :]
            break
    parts = inner[: -len(".py")].split("/")
    if parts[-1] == "__init__":
        module = ".".join(parts[:-1])
        return module, module
    return ".".join(parts), ".".join(parts[:-1])


def resolve_relative(package: str, level: int, module: str | None) -> str:
    if level == 0:
        return module or ""
    parts = package.split(".") if package else []
    climb = level - 1
    base = parts[: len(parts) - climb] if climb <= len(parts) else []
    if module:
        base = [*base, module]
    return ".".join(base)


def matches(name: str, target: str) -> bool:
    return name == target or name.startswith(target + ".")
