from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pytest import Config, Session, TestReport

INVOCATION = "sh scripts/run-tests.sh"
TEST_FILE = re.compile(r"(?:[\w.-]+/)*test_[\w.-]+\.py", re.ASCII)


def selectors(run: str) -> tuple[str, ...]:
    if not run.startswith(INVOCATION + " "):
        return ()
    files = tuple(run[len(INVOCATION) + 1:].split(" "))
    if not all(TEST_FILE.fullmatch(name) and not {".", ".."}.intersection(name.split("/")) for name in files):
        return ()
    return files if len(set(files)) == len(files) else ()


PLUGIN = "_vibe_engine_pytest_batch_report"
REPORT_ENV = "VIBE_ENGINE_PYTEST_BATCH_REPORT"
PASSED_PHASES = [("setup", "passed"), ("call", "passed"), ("teardown", "passed")]


@dataclass(frozen=True)
class Case:
    outcome: str
    seconds: float


@dataclass(frozen=True)
class SuiteReport:
    files: dict[str, list[Case]]
    seconds: float

    @classmethod
    def read(cls, path: Path) -> SuiteReport | None:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            files = {name: [Case(*case) for case in cases] for name, cases in document.items()}
            durations = [case.seconds for cases in files.values() for case in cases]
            if any(not math.isfinite(duration) or duration < 0 for duration in durations):
                return None
            return cls(files, sum(durations))
        except (OSError, AttributeError, TypeError, ValueError):
            return None


class _Recorder:
    def __init__(self, path: Path, config: Config) -> None:
        self.path = path
        self.config = config
        self.collected: list[tuple[str, str]] = []
        self.phases: dict[str, list[tuple[str, str]]] = {}
        self.seconds: dict[str, float] = {}

    def pytest_collection_finish(self, session: Session) -> None:
        self.collected = [(item.nodeid, Path(os.path.relpath(item.path, session.startpath)).as_posix()) for item in session.items]

    def pytest_xdist_node_collection_finished(self, node: object, ids: list[str]) -> None:
        if self.collected:
            return
        start = Path(self.config.invocation_params.dir)
        root = Path(self.config.rootpath)
        self.collected = [(nodeid, Path(os.path.relpath(root / nodeid.split("::", 1)[0], start)).as_posix()) for nodeid in ids]

    def pytest_runtest_logreport(self, report: TestReport) -> None:
        self.phases.setdefault(report.nodeid, []).append((report.when, report.outcome))
        self.seconds[report.nodeid] = self.seconds.get(report.nodeid, 0.0) + report.duration

    def pytest_sessionfinish(self) -> None:
        files: dict[str, list[tuple[str, float]]] = {}
        for nodeid, relative in self.collected:
            phases = self.phases.get(nodeid, [])
            outcome = self._outcome(phases)
            files.setdefault(relative, []).append((outcome, self.seconds.get(nodeid, 0.0)))
        self.path.write_text(json.dumps(files, allow_nan=False), encoding="utf-8")

    @staticmethod
    def _outcome(phases: list[tuple[str, str]]) -> str:
        if phases == PASSED_PHASES:
            return "passed"
        if any(outcome == "failed" for _, outcome in phases):
            return "failed"
        return "unproven"


def pytest_configure(config: Config) -> None:
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(_Recorder(Path(os.environ[REPORT_ENV]), config))
