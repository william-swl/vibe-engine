from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class TextEdit:
    start: int
    original: str
    replacement: str
    source: str = field(repr=False)


@dataclass(frozen=True)
class Fix:
    applicability: str
    message: str = ""
    edit: TextEdit | None = field(default=None, compare=False)

    @property
    def safe(self) -> bool:
        return self.applicability == "safe"


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int
    message: str
    fingerprint: str
    fix: Fix | None = field(default=None, compare=False)
    related: tuple[str, ...] = field(default=(), compare=False)

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.rule, self.path, self.fingerprint)
