from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from itertools import groupby
from pathlib import Path, PurePosixPath

from .messages import tr
from . import baseline, evidence, pytest_batch, pytest_selection, rules_verify
from .architecture import ImportGraph
from .checks import doclinks, mypy, tsc
from .checks.shared import COMMENT_BAN
from .config import CONFIG_NAME, IMPORT_CYCLE, Command, Config, Guidance, under
from .files import discover, python_stubs
from .languages import REGISTRY
from .model import Violation

OUTPUT_TAIL = 40


@dataclass
class CommandResult:
    name: str
    run: str
    ok: bool
    output: str
    timed_out: bool = False
    seconds: float = 0.0
    shared_from: str = ""
    selection: str = ""
    reused_evidence: bool = False


@dataclass
class Result:
    gate: str | None
    violations: list[Violation]
    new: list[Violation]
    allowed: Counter
    loose: int
    rewrote: bool
    has_baseline: bool
    errors: list[str]
    commands: list[CommandResult]
    files: frozenset[str] = frozenset()
    notices: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    static_seconds: float = 0.0
    command_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        if self.new or self.errors:
            return False
        if self.gate in ("commit", "ci") and self.loose:
            return False
        return all(command.ok or (command.timed_out and self.gate == "hook") for command in self.commands)


@dataclass
class Collected:
    violations: list[Violation]
    errors: list[str]
    notices: list[str]
    files: set[str]
    graph: ImportGraph | None = None


def _with_guidance(violations: list[Violation], guidance: tuple[Guidance, ...]) -> list[Violation]:
    if not guidance:
        return violations
    ordered = sorted(guidance, key=lambda item: len(item.rule), reverse=True)
    guided = []
    for violation in violations:
        matched = next((item for item in ordered if violation.rule.startswith(item.rule)), None)
        if matched:
            violation = replace(violation, message=tr("{0} Project guidance: {1}").format(violation.message, matched.instead))
        guided.append(violation)
    return guided


def collect_full(
    config: Config, restrict: set[str] | None = None, *, with_mypy: bool = True, staged: bool = False,
    with_cycles: bool = True, graph_only: bool = False, with_tsc: bool = True,
) -> Collected:
    discovered = discover(config)
    if graph_only:
        config = replace(config, comment_ban=False, no_suppression=False, docstrings="allow", ruff_enabled=False, shellcheck_enabled=False, banned=())
    graph = ImportGraph(config, discovered) if graph_only or (config.import_cycles and with_cycles and restrict is None) else None
    violations: list[Violation] = []
    errors: list[str] = []
    notices: list[str] = []
    files: set[str] = set()
    for name in config.languages:
        if graph_only and name == "shell":
            continue
        wanted = discovered[name] if restrict is None else [rel for rel in discovered[name] if rel in restrict]
        outcome = REGISTRY[name].check(config, wanted, graph)
        violations += outcome.violations
        errors += outcome.errors
        notices += outcome.notices
        files.update(discovered[name])
    if graph is not None and not graph_only:
        violations += graph.violations()
    collected = Collected(violations, errors, notices, files, graph)
    if restrict is None and not graph_only:
        _project_checks(config, discovered, collected, staged, with_mypy, with_tsc)
    if config.comment_exclude:
        violations = [
            violation
            for violation in violations
            if not (violation.rule == COMMENT_BAN and any(under(violation.path, prefix) for prefix in config.comment_exclude))
        ]
    violations.sort(key=lambda violation: (violation.path, violation.line, violation.rule))
    collected.violations = _with_guidance(violations, config.guidance)
    return collected


def _project_checks(
    config: Config, discovered: dict[str, list[str]], collected: Collected, staged: bool, with_mypy: bool, with_tsc: bool,
) -> None:
    check_mypy = config.mypy.enabled and with_mypy
    check_tsc = config.tsc.enabled and with_tsc
    env = _shell_env(config.root, snapshot_env(config) if staged else None) if check_mypy or check_tsc else {}
    if check_mypy:
        type_files = {path for path in (*discovered["python"], *python_stubs(config)) if config.mypy.covers(path)}
        collected.files.update(type_files)
        typed, mypy_error, type_notices = mypy.check(config, type_files, env, staged)
        collected.violations.extend(typed)
        collected.notices.extend(type_notices)
        if mypy_error:
            collected.errors.append(mypy_error)
    if check_tsc:
        typed, tsc_error = tsc.check(config, set(discovered["js"]), env)
        collected.violations.extend(typed)
        if tsc_error:
            collected.errors.append(tsc_error)
    if config.docs.enabled:
        links, docs_errors, docs_files = doclinks.check(config)
        collected.violations.extend(links)
        collected.errors.extend(docs_errors)
        collected.files.update(docs_files)


def collect(config: Config) -> tuple[list[Violation], list[str], set[str]]:
    collected = collect_full(config)
    return collected.violations, collected.errors, collected.files


def glob_match(path: str, pattern: str) -> bool:
    return evidence.glob_match(path, pattern)


NO_GIT_HINT = "Staged commands run without Git history. Move history-dependent commands to CI or remove their reliance on Git."
GIT_BINDING = ("GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE", "GIT_PREFIX", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR", "GIT_NAMESPACE")


def command_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in GIT_BINDING}
    env.update(extra or {})
    return env


def project_env(root: Path, *, python: bool) -> dict[str, str]:
    env = command_env()
    previous = env.pop("VIRTUAL_ENV", "")
    bins = [entry for entry in env.get("PATH", os.defpath).split(os.pathsep)
            if not previous or Path(entry) != Path(previous) / "bin"]
    for name in ("PYTHONHOME", "PYTHONPATH", "UV_PROJECT_ENVIRONMENT", "PIP_TARGET", "PIP_PREFIX", "PIP_USER",
                 "UV_WORKING_DIR", "UV_PROJECT", "UV_ACTIVE", "NODE_PATH", "npm_config_prefix"):
        env.pop(name, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    if python:
        venv = root / ".venv"
        env.update(VIRTUAL_ENV=str(venv), UV_PROJECT_ENVIRONMENT=str(venv), PIP_REQUIRE_VIRTUALENV="true")
        bins.insert(0, str(venv / "bin"))
    env["PATH"] = os.pathsep.join(bins)
    return env


def _shell_env(cwd: Path, extra: dict[str, str] | None) -> dict[str, str]:
    if (cwd / ".venv/pyvenv.cfg").is_file() and not (cwd / ".venv").is_symlink():
        return {**project_env(cwd, python=True), **(extra or {})}
    return command_env(extra)


def _run_shell(command: str, cwd: Path, timeout: int, extra_env: dict[str, str] | None = None) -> tuple[int, str, bool]:
    try:
        process = subprocess.Popen(
            ["/bin/sh", "-c", command],
            cwd=cwd,
            env=_shell_env(cwd, extra_env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except (OSError, ValueError) as error:
        return 127, tr("Cannot start command: {0}").format(error), False
    try:
        output, _ = process.communicate(timeout=timeout)
        return process.returncode, output or "", False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
        output, _ = process.communicate()
        return -1, output or "", True


@dataclass(frozen=True)
class _Execution:
    code: int
    output: str
    timed_out: bool
    seconds: float
    conclusive: bool = True


@dataclass(frozen=True)
class _CommandRunner:
    config: Config
    home: Config | None
    env: dict[str, str] | None
    record_evidence: bool
    commit_tree: str | None

    def _digest(self, command: Command) -> str:
        return evidence.digest(self.config, command) if command.verify else ""

    def _execute(self, command: Command, args: str = "", env: dict[str, str] | None = None) -> _Execution:
        started = time.monotonic()
        code, output, timed_out = _run_shell(command.run + args, self.config.root, command.timeout, env or self.env)
        return _Execution(code, output, timed_out, time.monotonic() - started)

    def _result(self, command: Command, before: str, execution: _Execution, shared_from: str = "") -> CommandResult:
        passed = execution.code == 0 and not execution.timed_out
        tail = "\n".join(execution.output.strip().splitlines()[-OUTPUT_TAIL:])
        if execution.timed_out and not shared_from:
            tail = tr("Timed out after {0}s.\n{1}").format(command.timeout, tail).strip()
        if self.env and not passed and "not a git repository" in execution.output.lower():
            tail = f"{tail}\n{tr(NO_GIT_HINT)}".strip()
        if command.verify and execution.conclusive:
            problem = evidence.settle(self.config, command, before, passed, execution.timed_out,
                                      execution.output, execution.seconds, self.home.root if self.home else None,
                                      record_evidence=self.record_evidence,
                                      commit_tree=self.commit_tree if command.defer_to_commit else None)
            if problem:
                passed = False
                tail = f"{tail}\n{problem}".strip()
        return CommandResult(command.name, command.run, passed, tail, execution.timed_out, execution.seconds, shared_from)

    def run(self, command: Command, group: list[Command]) -> list[CommandResult]:
        if (not group and command.defer_to_commit and self.commit_tree and self.home
                and evidence.reusable_commit(self.config, command, self.home.root, self.commit_tree)):
            return [CommandResult(command.name, command.run, True, tr("Reused verification for this staged snapshot."), reused_evidence=True)]
        before = self._digest(command)
        if not group:
            return [self._result(command, before, self._execute(command))]
        digests = {member.name: self._digest(member) for member in group}
        run, report = self._run_suite(command)
        results = [self._result(command, before, run)]
        for member in group:
            replayed = _shared_execution(member, command.name, run, report)
            if replayed is None:
                results.append(self._result(member, digests[member.name], self._execute(member)))
            else:
                results.append(self._result(member, digests[member.name], replayed, command.name))
        return results

    def run_selected(self, command: Command, plan_data: pytest_selection.SelectionPlan) -> CommandResult:
        with tempfile.TemporaryDirectory(prefix="vibe-select-") as folder:
            plugin = "_vibe_engine_pytest_selection"
            plan = Path(folder) / "plan.json"
            plan.write_text(json.dumps(asdict(plan_data)), encoding="utf-8")
            shutil.copyfile(Path(__file__).with_name("pytest_selection_plugin.py"), plan.with_name(plugin + ".py"))
            env = _shell_env(self.config.root, self.env)
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [folder, env.get("PYTHONPATH")]))
            env["VIBE_ENGINE_PYTEST_SELECTION"] = str(plan)
            execution = self._execute(command, f" -p {plugin}", env)
            result = self._result(command, "", execution)
            report = plan.with_suffix(".result")
            if report.is_file():
                kept, total, files = json.loads(report.read_text(encoding="utf-8"))
                result.selection = tr("pytest selected {0}/{1} items ({2} files)").format(kept, total, len(files))
                result.output = tr("{0}: {1}").format(result.selection, tr(", ").join(files)) + "\n" + result.output
            return result

    def _run_suite(self, command: Command) -> tuple[_Execution, pytest_batch.SuiteReport | None]:
        with tempfile.TemporaryDirectory(prefix="vibe-pytest-") as folder:
            path = Path(folder) / "results.json"
            shutil.copyfile(pytest_batch.__file__, Path(folder) / f"{pytest_batch.PLUGIN}.py")
            env = _shell_env(self.config.root, self.env)
            paths = [folder, env.get("PYTHONPATH", "")]
            env["PYTHONPATH"] = os.pathsep.join(filter(None, paths))
            env[pytest_batch.REPORT_ENV] = str(path)
            run = self._execute(command, f" -p {pytest_batch.PLUGIN}", env)
            report = pytest_batch.SuiteReport.read(path) if not run.timed_out and run.code in (0, 1) else None
            return run, report


def _shared_execution(
    member: Command, suite: str, run: _Execution, report: pytest_batch.SuiteReport | None,
) -> _Execution | None:
    files = pytest_batch.selectors(member.run)
    prefix = tr("Shared pytest results from {0}").format(suite)
    if report is None:
        return _Execution(1, tr("{0}: suite incomplete or report unreadable.").format(prefix), run.timed_out, 0, False)
    groups = [report.files.get(name, []) for name in files]
    cases = [case for group in groups for case in group]
    seconds = sum(case.seconds for case in cases)
    if any(case.outcome == "failed" for case in cases):
        return _Execution(1, tr("{0}: some cases failed.").format(prefix), False, seconds)
    if not all(groups) or any(case.outcome != "passed" for case in cases):
        return _Execution(1, tr("{0}: some files or cases were skipped.").format(prefix), False, seconds, False)
    overhead = max(0.0, run.seconds - report.seconds)
    if seconds + overhead > member.timeout:
        return None
    return _Execution(0, tr("{0}: {1} passed.").format(prefix, len(cases)), False, seconds)


def _selected(config: Config, command: Command, gate: str | None, touched: set[str] | None) -> bool:
    if gate is not None and gate not in command.gates and not (gate == "ci" and command.verify):
        return False
    if touched is not None and command.selects_pytest and gate in ("hook", "commit") and command.files in ((), ("**/*.py",)):
        return pytest_selection.suite_inputs(config, touched, command.run)
    return touched is None or not command.files or any(evidence.matches(command, path) for path in touched)


def run_commands(
    config: Config,
    gate: str | None,
    touched: set[str] | None = None,
    home: Config | None = None,
    extra_env: dict[str, str] | None = None,
    *,
    record_evidence: bool = True,
    pytest_paths: set[str] | None = None,
    commit_tree: str | None = None,
) -> list[CommandResult]:
    local_paths = pytest_paths if pytest_paths is not None else touched
    selected = (command for command in config.commands
                if _selected(config, command, gate, local_paths if command.selects_pytest else touched))

    runner = _CommandRunner(config, home, extra_env, record_evidence, commit_tree)
    results: list[CommandResult] = []
    for name, commands in groupby(selected, key=lambda command: command.pytest_batch or command.name):
        block = list(commands)
        suite = next((command for command in block if command.name == name), None)
        if suite is None:
            for command in block:
                results.extend(runner.run(command, []))
            continue
        members = [command for command in block if command is not suite]
        fallback = pytest_batch.selectors(suite.run) if suite.selects_pytest else ()
        if (suite.selects_pytest and not members and local_paths and gate in ("hook", "commit")
                and (plan := pytest_selection.impact(config, local_paths, fallback))):
            invocation = replace(suite, run=pytest_batch.INVOCATION) if fallback else suite
            results.append(runner.run_selected(invocation, plan))
            continue
        executed = {result.name: result for result in runner.run(suite, members)}
        results.extend(executed[command.name] for command in block)
    return results


def snapshot_env(checked: Config) -> dict[str, str]:
    roots = [str((checked.root / name.strip("/")).resolve()) for name in checked.source_roots]
    inherited = os.environ.get("PYTHONPATH")
    return {
        "PYTHONPATH": os.pathsep.join([*roots, *([inherited] if inherited else [])]),
        "GIT_CEILING_DIRECTORIES": tempfile.gettempdir(),
    }


def run_files(config: Config, files: set[str]) -> Result:
    collected = collect_full(config, files)
    stored = baseline.load(config.root)
    comparison = baseline.compare(collected.violations, stored if stored is not None else Counter(), collected.files)
    return Result(
        gate="edit",
        violations=collected.violations,
        new=comparison.new,
        allowed=comparison.allowed,
        loose=comparison.loose,
        rewrote=False,
        has_baseline=stored is not None,
        errors=collected.errors,
        commands=[],
        files=frozenset(collected.files),
        notices=collected.notices,
    )


def run_check(
    config: Config,
    gate: str | None = None,
    with_commands: bool = True,
    only: set[str] | None = None,
    source: Config | None = None,
    check_rules: bool = True,
    with_mypy: bool | None = None,
    command_paths: set[str] | None = None,
    *,
    with_tsc: bool = True,
    record_evidence: bool = True,
    pytest_paths: set[str] | None = None,
    commit_tree: str | None = None,
) -> Result:
    started = time.monotonic()
    checked = source or config
    run_mypy = with_mypy if with_mypy is not None else (gate is None or gate in checked.mypy.gates)
    if gate == "hook" and only is not None:
        run_mypy = run_mypy and any(path.endswith((".py", ".pyi")) for path in only)
    run_cycles = gate != "hook"
    run_tsc = with_tsc and (gate is None or gate in checked.tsc.gates) and (gate != "hook" or tsc.affected(checked, only))
    collected = collect_full(checked, with_mypy=run_mypy, staged=source is not None, with_cycles=run_cycles, with_tsc=run_tsc)
    stored = baseline.load(checked.root)
    base = stored if stored is not None else Counter()
    skipped = {rule for run, rule in ((run_mypy, mypy.PREFIX), (run_tsc, tsc.PREFIX), (run_cycles, IMPORT_CYCLE)) if not run}
    held = Counter({key: count for key, count in base.items() if key[0].startswith(tuple(skipped))})
    comparison = baseline.compare(collected.violations, base - held, collected.files)
    comparison.allowed.update(held)
    rewrote = False
    if stored is not None and gate not in ("commit", "ci") and source is None and not collected.errors and comparison.allowed != base:
        baseline.save(config.root, comparison.allowed, config.languages, config.shared_digests, config.shared_rule_names)
        rewrote = True
    errors = list(collected.errors)
    if gate in ("commit", "ci") and check_rules:
        errors += [tr("Rule check failed for {0}: {1}").format(failure.rule, failure.message) for failure in rules_verify.verify(checked)]
    new = comparison.new
    if only is not None:
        related = only | {parent.as_posix() for path in only for parent in PurePosixPath(path).parents}
        new = [violation for violation in new if violation.path in only or related.intersection(violation.related)]
    commands_started = time.monotonic()
    touched = only if command_paths is None else command_paths
    if command_paths is not None and CONFIG_NAME in command_paths:
        touched = None
    commands = run_commands(
        checked, gate, touched, config, snapshot_env(checked) if source else None, record_evidence=record_evidence,
        pytest_paths=pytest_paths, commit_tree=commit_tree,
    ) if with_commands else []
    return Result(
        gate=gate,
        violations=collected.violations,
        new=new,
        allowed=comparison.allowed,
        loose=comparison.loose,
        rewrote=rewrote,
        has_baseline=stored is not None,
        errors=errors,
        commands=commands,
        files=frozenset(collected.files),
        notices=collected.notices,
        static_seconds=commands_started - started,
        command_seconds=time.monotonic() - commands_started,
    )
