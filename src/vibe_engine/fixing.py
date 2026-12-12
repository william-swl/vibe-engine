from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .messages import tr
from . import astgrep, engine_dir
from .checks.doclinks import ABSOLUTE
from .checks.ruff import CHUNK
from .checks.shellcheck import optional_args
from .config import Config, under
from .files import git
from .model import TextEdit, Violation

STDERR_TAIL = 300


def safe_fixes(violations: list[Violation]) -> list[Violation]:
    return [violation for violation in violations if violation.fix and violation.fix.safe]


FILES_SLOT = "{files}"
PATHS_SLOT = "{paths}"


def auto_fix_template(rule: str) -> str | None:
    if rule == ABSOLUTE:
        return f"vibe-engine fix --rule {ABSOLUTE} {PATHS_SLOT}"
    code = rule.partition(":")[2]
    if rule.startswith("ruff:"):
        return f"ruff check --fix --select {shlex.quote(code)} -- {FILES_SLOT}"
    if rule.startswith("shellcheck:"):
        return f"for f in {FILES_SLOT}; do shellcheck -f diff --include={shlex.quote(code)} -- \"$f\" | git apply; done"
    return None


def auto_fix_command(rule: str, files: list[str]) -> str | None:
    files = sorted(set(files))
    template = auto_fix_template(rule)
    if not files or template is None:
        return None
    if rule == ABSOLUTE:
        paths = (f"./{name}" if name.startswith("-") else name for name in files)
        return template.replace(PATHS_SLOT, " ".join(f"--path {shlex.quote(path)}" for path in paths))
    return template.replace(FILES_SLOT, " ".join(shlex.quote(name) for name in files))


@dataclass
class FixReport:
    lines: list[str]
    attempted: int


def _patch_command(config: Config) -> list[str]:
    inside = git(config.root, "rev-parse", "--is-inside-work-tree")
    return ["git", "apply", "-"] if inside.stdout.strip() == "true" else ["patch", "-p1", "-s"]


def _apply_diff(config: Config, diff: str) -> bool:
    command = _patch_command(config)
    try:
        finished = subprocess.run(command, cwd=config.root, input=diff, capture_output=True, encoding="utf-8", errors="replace", check=False)
    except OSError:
        return False
    return finished.returncode == 0


def ruff_batches(config: Config, codes: set[str], files: list[str]) -> Iterator[list[str]]:
    command = [sys.executable, "-m", "ruff", "check", "--fix", "--select", ",".join(sorted(codes)), "--force-exclude", "--no-unsafe-fixes", "--exit-zero"]
    if (admin := engine_dir.managed_admin(config.root)) is not None:
        command.extend(["--cache-dir", str(admin / "vibe-engine-ruff-cache")])
    for start in range(0, len(files), CHUNK):
        yield [*command, "--", *files[start : start + CHUNK]]


def _fix_ruff(config: Config, codes: set[str], files: list[str]) -> str | None:
    for batch in ruff_batches(config, codes, files):
        try:
            finished = subprocess.run(batch, cwd=config.root, capture_output=True, encoding="utf-8", errors="replace", check=False)
        except OSError as error:
            return tr("Cannot start Ruff: {0}").format(error)
        if finished.returncode != 0:
            return tr("Ruff failed: {0}").format(finished.stderr.strip()[-STDERR_TAIL:])
    return None


def _shell_command(config: Config, executable: str, name: str, codes: set[str]) -> list[str]:
    return [executable, "-f", "diff", "-S", config.shellcheck_severity, *optional_args(config), f"--include={','.join(sorted(codes))}", "--", name]


def _fix_shell(config: Config, files: list[str], codes: set[str], *, dry_run: bool) -> list[str]:
    executable = astgrep.find_tool("shellcheck")
    if executable is None:
        return [astgrep.missing("shellcheck", "shellcheck-py", tr("ShellCheck fixes"))]
    notes = []
    for name in files:
        command = _shell_command(config, executable, name, codes)
        if dry_run:
            notes.append(f"  {shlex.join(command)} | {shlex.join(_patch_command(config))}")
            continue
        try:
            finished = subprocess.run(command, cwd=config.root, capture_output=True, encoding="utf-8", errors="replace", check=False)
        except OSError as error:
            notes.append(tr("Cannot start ShellCheck: {0}").format(error))
            break
        if finished.returncode not in (0, 1):
            notes.append(tr("ShellCheck failed on {0}: {1}").format(name, finished.stderr.strip()[-STDERR_TAIL:]))
        elif finished.stdout.strip() and not _apply_diff(config, finished.stdout):
            notes.append(tr("Could not apply the ShellCheck patch to {0}.").format(name))
    return notes


def _write_text_edit(path: Path, source: str, updated: str) -> bool:
    with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as handle:
        scratch = Path(handle.name)
    try:
        scratch.write_bytes(updated.encode("utf-8"))
        if path.resolve() != path or path.read_bytes() != source.encode("utf-8"):
            return False
        scratch.chmod(path.stat().st_mode)
        os.replace(scratch, path)
        return True
    finally:
        scratch.unlink(missing_ok=True)


def _fix_text(config: Config, violations: list[Violation]) -> list[str]:
    by_file: dict[str, list[TextEdit]] = defaultdict(list)
    for violation in violations:
        if violation.fix and violation.fix.edit is not None:
            by_file[violation.path].append(violation.fix.edit)
    notes = []
    root = config.root.resolve()
    for rel, edits in sorted(by_file.items()):
        path = root / rel
        try:
            source = edits[0].source
            updated = source
            for edit in sorted(edits, key=lambda item: item.start, reverse=True):
                end = edit.start + len(edit.original)
                updated = updated[:edit.start] + edit.replacement + updated[end:]
            if not _write_text_edit(path, source, updated):
                notes.append(tr("{0} changed after checking. Run fix again.").format(rel))
        except (OSError, UnicodeError) as error:
            notes.append(tr("Cannot fix {0}: {1}").format(rel, error))
    return notes


def selected_fixes(violations: list[Violation], rules: list[str] | None, paths: list[str] | None) -> list[Violation]:
    return [
        violation
        for violation in safe_fixes(violations)
        if (not rules or any(violation.rule.startswith(prefix) for prefix in rules))
        and (not paths or any(under(violation.path, prefix) for prefix in paths))
    ]


def _tool_fixes(config: Config, chosen: list[Violation], dry_run: bool) -> list[str]:
    lines: list[str] = []
    ruff_files = sorted({violation.path for violation in chosen if violation.rule.startswith("ruff:")})
    if ruff_files:
        codes = {violation.rule.partition(":")[2] for violation in chosen if violation.rule.startswith("ruff:")}
        if dry_run:
            lines.extend("  " + shlex.join(batch) for batch in ruff_batches(config, codes, ruff_files))
        elif problem := _fix_ruff(config, codes, ruff_files):
            lines.append(problem)
    shell_files = sorted({violation.path for violation in chosen if violation.rule.startswith("shellcheck:")})
    if shell_files:
        shell_codes = {violation.rule.partition(":")[2] for violation in chosen if violation.rule.startswith("shellcheck:")}
        lines += _fix_shell(config, shell_files, shell_codes, dry_run=dry_run)
    return lines


def apply(
    config: Config,
    violations: list[Violation],
    rules: list[str] | None = None,
    paths: list[str] | None = None,
    dry_run: bool = False,
) -> FixReport:
    chosen = selected_fixes(violations, rules, paths)
    by_rule: dict[str, list[Violation]] = defaultdict(list)
    for violation in chosen:
        by_rule[violation.rule].append(violation)
    lines: list[str] = []
    if not chosen:
        return FixReport([tr("No safe fixes available.")], 0)
    for rule, found in sorted(by_rule.items()):
        files = sorted({violation.path for violation in found})
        lines.append(tr("{0}: {1} findings in {2} files").format(rule, len(found), len(files)))
        if dry_run and rule == ABSOLUTE:
            lines += [tr("{0}: {1}").format(f"    {item.path}:{item.line}", item.fix.message) for item in found if item.fix]
    if dry_run:
        lines.insert(0, tr("Run from {0}").format(config.root))
    lines.extend(_tool_fixes(config, chosen, dry_run))
    if not dry_run:
        lines += _fix_text(config, by_rule.get(ABSOLUTE, []))
    return FixReport(lines, len(chosen))
