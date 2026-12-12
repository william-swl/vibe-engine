from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ..messages import tr
from ..config import Config
from ..model import Violation

if TYPE_CHECKING:
    from ..architecture import ImportGraph


@dataclass
class Outcome:
    violations: list[Violation] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)

    def read_sources(self, root: Path, files: list[str]) -> Iterator[tuple[str, str]]:
        for relative in files:
            try:
                text = (root / relative).read_text(encoding="utf-8-sig", errors="replace")
            except OSError as error:
                self.errors.append(tr("Cannot read source file {0}: {1}").format(relative, error))
                continue
            yield relative, text


class Language:
    name: str

    def check(self, config: Config, files: list[str], graph: ImportGraph | None = None) -> Outcome:
        raise NotImplementedError

    def tool_versions(self) -> dict[str, str]:
        return {}
