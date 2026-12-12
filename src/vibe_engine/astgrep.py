from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from .messages import tr
from .config import BannedApi
from .model import Violation

CHUNK = 300
STDERR_TAIL = 400


@dataclass(frozen=True)
class Match:
    rule: str
    path: str
    line: int
    column: int
    text: str


def find_tool(name: str) -> str | None:
    sibling = Path(sys.executable).parent / name
    if sibling.is_file():
        return str(sibling)
    return shutil.which(name)


def distribution_version(distribution: str) -> str | None:
    try:
        return metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return None


def missing(tool: str, package: str, purpose: str) -> str:
    return (
        tr("Cannot find {0}. Skipped {1}. Run `pip install {2}` in the vibe-engine environment or reinstall vibe-engine.").format(tool, purpose, package)
    )


def relative(path: str) -> str:
    return path.removeprefix("./")


def scan(root: Path, rules: list[dict], files: list[str]) -> tuple[list[Match], list[str]]:
    if not rules or not files:
        return [], []
    executable = find_tool("ast-grep")
    if executable is None:
        return [], [missing("ast-grep", "ast-grep-cli", tr("comment and pattern checks"))]
    folder = Path(tempfile.mkdtemp(prefix="vibe-engine-"))
    try:
        rule_file = folder / "rules.json"
        rule_file.write_text("\n---\n".join(json.dumps(rule) for rule in rules) + "\n", encoding="utf-8")
        found: list[Match] = []
        errors: list[str] = []
        for start in range(0, len(files), CHUNK):
            paths = [f"./{name}" for name in files[start : start + CHUNK]]
            command = [executable, "scan", "--rule", str(rule_file), "--json=stream", *paths]
            try:
                finished = subprocess.run(command, cwd=root, capture_output=True, encoding="utf-8", errors="replace", check=False)
            except OSError as error:
                errors.append(tr("Cannot start ast-grep: {0}").format(error))
                break
            errors += _stderr_errors(finished.stderr)
            if finished.returncode != 0:
                tail = finished.stderr.strip()[-STDERR_TAIL:]
                errors.append(tr("ast-grep failed (exit {0}): {1}").format(finished.returncode, tail))
                continue
            found += _parse(finished.stdout, errors)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    found.sort(key=lambda match: (match.path, match.line, match.column, match.rule))
    return found, errors


def _stderr_errors(stderr: str) -> list[str]:
    return [tr("ast-grep error: {0}").format(line.strip()) for line in stderr.splitlines() if line.startswith("ERROR")]


def _parse(output: str, errors: list[str]) -> list[Match]:
    found = []
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            start = item["range"]["start"]
            found.append(Match(item["ruleId"], relative(item["file"]), start["line"] + 1, start["column"], item["text"]))
        except (ValueError, KeyError, TypeError):
            errors.append(tr("Cannot parse ast-grep output: {0}").format(line[:200]))
    return found


def _source_regex(module: str) -> str:
    return "^[\"']" + re.escape(module) + "(?:/[^\"']*)?[\"']$"


def _call_function_rule(parts: list[str]) -> dict:
    name = parts[-1]
    exact = f"^{re.escape(name)}$"
    if len(parts) == 1:
        kind = name if name in {"this", "super", "import", "undefined", "null", "true", "false"} else "identifier"
        return {"kind": kind, "regex": exact}
    return {
        "kind": "member_expression",
        "all": [
            {"has": {"field": "object", **_call_function_rule(parts[:-1])}},
            {"has": {"field": "property", "kind": "property_identifier", "regex": exact}},
        ],
        "not": {"has": {"kind": "optional_chain"}},
    }


def banned_rules(items: list[BannedApi], ast_languages: tuple[str, ...]) -> tuple[list[dict], dict[str, BannedApi]]:
    rules = []
    index = {}
    for number, item in enumerate(items):
        body: dict
        if item.form == "command":
            body = {"kind": "command", "has": {"field": "name", "regex": f"^{re.escape(item.api)}$"}}
        elif item.form == "call":
            body = {
                "kind": "call_expression",
                "pattern": "$F($$$A)",
                "has": {"field": "function", **_call_function_rule(item.api.split("."))},
            }
        elif item.form == "import":
            names = "|".join(re.escape(name) for name in item.names)
            body = {"any": [
                {
                    "kind": f"{form}_specifier",
                    "has": {"field": "name", "regex": f"^(?:{names})$"},
                    "inside": {
                        "stopBy": "end",
                        "kind": f"{form}_statement",
                        "has": {"field": "source", "kind": "string", "regex": _source_regex(item.api)},
                    },
                }
                for form in ("import", "export")
            ]}
        else:
            body = {"pattern": item.pattern}
        for language in ast_languages:
            if item.syntax == "typescript" and language not in ("typescript", "tsx"):
                continue
            rule_id = f"banned-{number}|{language}"
            rules.append({"id": rule_id, "language": language, "rule": body})
            index[rule_id] = item
    return rules, index


_SPECIFIER = re.compile(r"(?:type\s+)?([\w$]+)")


def banned_violations(matches: list[Match], index: dict[str, BannedApi], sources: dict[str, list[str]]) -> list[Violation]:
    found = []
    for match in matches:
        item = index.get(match.rule)
        if item is None or not item.applies_to(match.path):
            continue
        name = item.api
        if item.form == "import":
            imported = _SPECIFIER.match(match.text)
            name = f"{item.api}.{imported.group(1)}" if imported else item.api
        lines = sources[match.path]
        found.append(Violation(f"banned:{name}", match.path, match.line, item.message, lines[match.line - 1].strip()))
    return found
