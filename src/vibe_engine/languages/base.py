from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..config import Config
from ..model import Violation

if TYPE_CHECKING:
    from ..architecture import ImportGraph


@dataclass
class Outcome:
    violations: list[Violation] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


class Language:
    name: str

    def check(self, config: Config, files: list[str], graph: ImportGraph | None = None) -> Outcome:
        raise NotImplementedError

    def tool_versions(self) -> dict[str, str]:
        return {}
