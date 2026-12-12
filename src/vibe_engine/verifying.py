from __future__ import annotations

import json
import shlex
import time
from pathlib import Path

from .messages import tr
from . import evidence, touch
from .config import CONFIG_NAME, Command, Config, ConfigError, load_config, parse_config
from .detect import FAST_SECONDS, VALIDATE_TIMEOUT
from .files import project_path, write_atomic
from .runner import OUTPUT_TAIL, _run_shell

COMPACT_TAIL = 20
COMPACT_SUMMARY_LIMIT = 160


def _tail(output: str, *, compact: bool = False) -> str:
    limit = COMPACT_TAIL if compact else OUTPUT_TAIL
    return "\n".join(output.strip().splitlines()[-limit:])


def run(config: Config, name: str, *, compact: bool = False) -> tuple[bool, list[str]]:
    command = next((item for item in config.commands if item.name == name), None)
    if command is None:
        known = tr(", ").join(item.name for item in config.commands) or tr("(no commands yet)")
        raise ConfigError(tr("Unknown command {0} in engine.toml. Available: {1}").format(name, known))
    before = evidence.digest(config, command) if command.verify else ""
    started = time.monotonic()
    code, output, timed_out = _run_shell(command.run, config.root, command.timeout)
    seconds = time.monotonic() - started
    passed = code == 0 and not timed_out
    problem = evidence.settle(config, command, before, passed, timed_out, output, seconds) if command.verify else None
    lines = [tr("Running {0}: {1}").format(command.name, command.run), _tail(output, compact=compact)]
    if timed_out:
        return False, [*lines, tr("Stopped after {0}s.").format(command.timeout)]
    if code != 0:
        return False, [*lines, tr("Failed (exit {0}). No evidence saved. Prior evidence for this content was invalidated.").format(code)]
    if problem:
        return False, [*lines, problem]
    status = tr("Passed in {0:.1f}s").format(seconds)
    if command.verify:
        status += tr(". Saved evidence for {0} files.").format(len(evidence.covered_files(config, command)))
    else:
        status += tr(". Evidence requires verify = true.")
    if compact:
        summary = "".join(output.rstrip().splitlines()[-1:]).strip()[:COMPACT_SUMMARY_LIMIT]
        return True, [f"{command.name} {status}", summary]
    return True, [*lines, status]


def add(root: Path, name: str, run_text: str, files: list[str], feature: str, *, compact: bool = False) -> list[str]:
    config = load_config(root)
    if any(item.name == name for item in config.commands):
        raise ConfigError(tr("Command {0} already exists").format(name))
    if not files:
        raise ConfigError(tr("Provide at least one --files pattern"))
    draft = Command(name=name, run=run_text, files=tuple(files), verify=True)
    before = evidence.digest(config, draft)
    if not before:
        return [tr("Not added: {0}").format(evidence.no_coverage(draft))]
    started = time.monotonic()
    code, output, timed_out = _run_shell(run_text, root, VALIDATE_TIMEOUT)
    seconds = time.monotonic() - started
    if timed_out or code != 0:
        why = tr("Timed out after {0}s").format(VALIDATE_TIMEOUT) if timed_out else tr("Failed with exit code {0}").format(code)
        return [tr("Not added: {0}.").format(why), _tail(output, compact=compact)]
    if evidence.digest(config, draft) != before:
        return [tr("Not added: {0}").format(tr(evidence.CHANGED_DURING_RUN)), _tail(output, compact=compact)]
    gates = ["hook", "commit", "ci"] if seconds <= FAST_SECONDS else ["commit", "ci"]
    block = [
        "[[command]]",
        f"name = {json.dumps(name, ensure_ascii=False)}",
        *([f"feature = {json.dumps(feature, ensure_ascii=False)}"] if feature else []),
        f"run = {json.dumps(run_text, ensure_ascii=False)}",
        f"gates = [{', '.join(json.dumps(gate) for gate in gates)}]",
        f"timeout = {max(60, min(600, int(seconds * 3) + 30))}",
        f"files = [{', '.join(json.dumps(item) for item in files)}]",
        "verify = true",
    ]
    target = root / CONFIG_NAME
    original = target.read_text(encoding="utf-8")
    updated = original.rstrip("\n") + "\n\n" + "\n".join(block) + "\n"
    parse_config(updated, root)
    write_atomic(target, updated)
    fresh = load_config(root)
    command = next(item for item in fresh.commands if item.name == name)
    if evidence.matches(command, CONFIG_NAME):
        ok, lines = run(fresh, name, compact=compact)
        if not ok:
            if target.read_text(encoding="utf-8") == updated:
                write_atomic(target, original)
            return [tr("Not added. Verification failed with the new configuration."), *lines]
    else:
        evidence.write(fresh, command, output, seconds, before)
    where = tr("agent, commit, CI") if "hook" in gates else tr("commit and CI (agent checks evidence only)")
    return [tr("Added {0} in {1:.1f}s for {2}. Saved initial evidence.").format(name, seconds, where)]


def _query_paths(root: Path, paths: list[str] | None) -> set[str] | None:
    if paths is None:
        dirty = touch.dirty(root)
        return None if dirty is None else set(dirty)
    return {project_path(root, value) for value in paths}


def needed(config: Config, paths: list[str] | None = None, *, verbose: bool = False) -> list[str]:
    touched = _query_paths(config.root, paths)
    lines: list[str] = []
    pending = False
    for command in config.commands:
        if not command.verify or (touched is not None and not any(evidence.matches(command, rel) for rel in touched)):
            continue
        label = tr("{0} ({1})").format(command.name, command.feature) if command.feature else command.name
        if evidence.is_fresh(config, command):
            if verbose:
                lines.append(tr("{0}: valid evidence").format(label))
            continue
        if command.defer_to_commit:
            lines.append(tr("{0}: verified automatically at commit").format(label))
        else:
            lines.append(tr("{0}: pending → vibe-engine verify {1}").format(label, shlex.quote(command.name)))
        pending = True
    if not pending:
        lines.append(tr("No pending verification for current changes."))
    return lines
