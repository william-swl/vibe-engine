from __future__ import annotations

from .base import Language, Outcome
from .js import JsLanguage
from .python import PythonLanguage
from .shell import ShellLanguage

REGISTRY: dict[str, Language] = {language.name: language for language in (PythonLanguage(), ShellLanguage(), JsLanguage())}


def tool_versions(names: tuple[str, ...] | None = None) -> dict[str, str]:
    versions: dict[str, str] = {}
    for name, language in REGISTRY.items():
        if names is None or name in names:
            versions.update(language.tool_versions())
    return versions


__all__ = ["REGISTRY", "Language", "Outcome", "tool_versions"]
