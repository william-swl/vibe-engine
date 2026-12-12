from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .messages import tr
from . import __version__, baseline, doctor, events, evidence, fixing, rules_table, stats, trend
from .checks.shared import COMMENT_BAN, DOCSTRING_BAN, NO_SUPPRESSION
from .config import Config, language_of
from .model import Violation
from .runner import Result

SCHEMA = 1
DEFAULT_CONTEXT = 3
RUFF_RULE_URL = "https://docs.astral.sh/ruff/rules/{name}/"
SHELLCHECK_URL = "https://www.shellcheck.net/wiki/{code}"

ENGINE_NOTES = {
    COMMENT_BAN: (
        "Comments go stale and can excuse temporary workarounds.",
        "Fix workarounds first. Rename or extract functions and encode constraints with tests or vibe-engine rule.",
    ),
    NO_SUPPRESSION: (
        "Inline suppressions hide unresolved problems from checks.",
        "Fix the root cause or document why the project needs a rule change in engine.toml.",
    ),
    DOCSTRING_BAN: (
        "This project limits docstrings because they can excuse workarounds.",
        "Express usage with names and types. Follow the docstrings setting in engine.toml.",
    ),
}


def _ruff_docs(codes: set[str]) -> dict[str, dict]:
    if not codes:
        return {}
    command = [sys.executable, "-m", "ruff", "rule", "--all", "--output-format", "json"]
    try:
        finished = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", check=False)
        listed = json.loads(finished.stdout) if finished.returncode == 0 else []
    except (OSError, ValueError):
        return {}
    return {
        item["code"]: {
            "name": item.get("name", ""),
            "summary": item.get("summary", ""),
            "explanation": item.get("explanation", ""),
            "fix_availability": item.get("fix_availability", ""),
        }
        for item in listed
        if item.get("code") in codes
    }


def _what_it_does(explanation: str, fallback: str) -> str:
    found = re.search(r"##\s*What it does\s*\n+(.*?)(?:\n\s*\n|\n##|\Z)", explanation, re.DOTALL)
    return " ".join(found.group(1).split()) if found and found.group(1).strip() else fallback


def _configured(config: Config, rule: str) -> tuple[str, str] | None:
    kind, _, name = rule.partition(":")
    if kind == "banned":
        matches = [item for item in config.banned if name == item.api or name.startswith(item.api + ".")]
        if matches:
            item = max(matches, key=lambda item: len(item.api))
            return item.why, item.instead
    if kind == "boundary":
        for boundary in config.boundaries:
            if boundary.source == name:
                return boundary.why, boundary.instead
    return None


def _guidance(config: Config, rule: str) -> str:
    matched = [item for item in config.guidance if rule.startswith(item.rule)]
    return max(matched, key=lambda item: len(item.rule)).instead if matched else ""


def _language(rel: str) -> str:
    return "python" if rel.endswith(".pyi") else language_of(rel) or "other"


def _rule_entry(config: Config, rule: str, found: list[Violation], new_ids: set[int], ruff_docs: dict) -> dict:
    kind, _, name = rule.partition(":")
    entry: dict = {
        "kind": kind,
        "count": len(found),
        "new": sum(1 for violation in found if id(violation) in new_ids),
        "languages": sorted({_language(violation.path) for violation in found}),
        "why": "",
        "instead": "",
        "guidance": _guidance(config, rule),
        "fix_template": fixing.auto_fix_template(rule),
        "explanation": "",
        "url": "",
        "fix": {
            "safe": sum(1 for violation in found if violation.fix and violation.fix.safe),
            "unsafe": sum(1 for violation in found if violation.fix and not violation.fix.safe),
        },
        "messages": [message for message, _ in Counter(violation.message for violation in found).most_common(3)],
    }
    configured = _configured(config, rule)
    if configured:
        entry["why"], entry["instead"] = configured
    elif rule in ENGINE_NOTES:
        entry["why"], entry["instead"] = map(tr, ENGINE_NOTES[rule])
    if kind == "ruff" and name in ruff_docs:
        docs = ruff_docs[name]
        entry["why"] = _what_it_does(docs["explanation"], docs["summary"])
        entry["explanation"] = docs["explanation"]
        entry["url"] = RUFF_RULE_URL.format(name=docs["name"]) if docs["name"] else ""
    if kind == "mypy":
        entry["url"] = "https://mypy.readthedocs.io/en/stable/error_code_list.html"
        if name != "*":
            entry["url"] += f"#code-{name}"
    if kind == "shellcheck":
        entry["url"] = SHELLCHECK_URL.format(code="" if name == "*" else name)
    return entry


def _context(config: Config, cache: dict[str, list[str]], rel: str, line: int, size: int) -> dict | None:
    if size <= 0:
        return None
    if rel not in cache:
        try:
            cache[rel] = (config.root / rel).read_text(encoding="utf-8", errors="replace").split("\n")
        except OSError:
            cache[rel] = []
    lines = cache[rel]
    if not lines:
        return None
    start = max(1, line - size)
    end = min(len(lines), line + size)
    return {"start": start, "lines": lines[start - 1 : end]}


def _verification(config: Config) -> list[dict]:
    found = []
    for command in config.commands:
        if not command.verify:
            continue
        record = evidence.load(config.root, command.name)
        found.append(
            {
                "name": command.name,
                "feature": command.feature,
                "run": command.run,
                "files": len(evidence.covered_files(config, command)),
                "fresh": evidence.is_fresh(config, command),
                "at": (record or {}).get("at", ""),
            }
        )
    return found


def _attention_items(config: Config, found: dict, rules: dict[str, dict]) -> list[dict]:
    def item(rule: str, kind: str, text: str, count: int | None = None) -> dict:
        instead = (_configured(config, rule) or ("", ""))[1] or rules.get(rule, {}).get("instead", "")
        instead = instead if instead != "-" else ""
        guidance = _guidance(config, rule)
        return {"rule": rule, "kind": kind, "text": text, "count": count,
                "instead": instead, "guidance": guidance, "advice": guidance or instead}

    descriptions = {
        "released": tr("Released after 3 blocks with {} findings remaining"),
        "repeated": tr("Repeatedly blocked in {} sessions"),
        "longest": tr("Present in {} consecutive checks in one session"),
    }
    return [
        *(item(rule, kind, text.format(count), count) for kind, text in descriptions.items() for rule, count in found[kind].items()),
        *(item(rule, "quiet", tr("No blocks or baseline findings over {0} days").format(found['span_days'])) for rule in found["quiet"]),
        *(item(rule, "unproven", tr("No bad example demonstrates that the rule matches")) for rule in found["unproven"]),
    ]


def build(
    config: Config,
    result: Result,
    context: int = DEFAULT_CONTEXT,
    with_trend: bool = False,
    now: str | None = None,
    with_health: bool = False,
    history_root: Path | None = None,
) -> dict:
    moment = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    new_ids = {id(violation) for violation in result.new}
    by_rule: dict[str, list[Violation]] = {}
    for violation in result.violations:
        by_rule.setdefault(violation.rule, []).append(violation)
    ruff_docs = _ruff_docs({rule.partition(":")[2] for rule in by_rule if rule.startswith("ruff:")})
    rules = {rule: _rule_entry(config, rule, found, new_ids, ruff_docs) for rule, found in sorted(by_rule.items())}
    cache: dict[str, list[str]] = {}
    violations = [
        {
            "rule": violation.rule,
            "path": violation.path,
            "line": violation.line,
            "language": _language(violation.path),
            "status": "new" if id(violation) in new_ids else "baseline",
            "message": violation.message,
            "text": violation.fingerprint,
            "fix": {"applicability": violation.fix.applicability, "message": violation.fix.message} if violation.fix else None,
            "context": _context(config, cache, violation.path, violation.line, context),
        }
        for violation in result.violations
    ]
    counts = Counter(_language(rel) for rel in result.files)
    recorded = events.load(history_root or config.root) if with_health or with_trend else []
    summary = stats.summarize(recorded, include_empty=with_health)
    details = {}
    if with_health:
        declared = {row.rule: row for row in rules_table.effective(config)}
        for name, row in declared.items():
            entry = rules.setdefault(name, _rule_entry(config, name, [], new_ids, ruff_docs))
            entry.update(why=row.why, instead=row.instead, gates=row.gates, origin=row.origin, example=row.example)
        attention = stats.attention(config, recorded)
        attention_items = _attention_items(config, attention, rules)
        summary = {
            **(summary or {}),
            "trial": stats.trial_items(stats.trial(config, recorded)),
            "attention": attention_items,
        }
        details = {
            "health": doctor.diagnose(config, counts=dict(counts), recorded=recorded),
            "activity": {
                **stats.activity(recorded),
                "attention": attention,
                "advice": {item["rule"]: item["advice"] for item in attention_items},
            },
        }
    elif summary is not None:
        summary.pop("daily")
    return {
        "schema": 3 if with_health else SCHEMA,
        **details,
        "generated_at": moment,
        "engine": {"version": __version__, "tools": baseline.tool_versions(config.languages, config.shared_digests)},
        "repo": {"root": str(config.root)},
        "gate": result.gate,
        "summary": {
            "ok": result.ok,
            "total": len(result.violations),
            "new": len(result.new),
            "baselined": len(result.violations) - len(result.new),
            "loose": result.loose,
            "has_baseline": result.has_baseline,
            "rewrote": result.rewrote,
            "languages": list(config.languages),
            "files": {name: counts.get(name, 0) for name in config.languages},
            "errors": list(result.errors),
            "notices": list(result.notices),
            "warnings": list(result.warnings),
            "timing": {"static_seconds": round(result.static_seconds, 3), "command_seconds": round(result.command_seconds, 3)},
            "commands": [
                {"name": command.name, "run": command.run, "ok": command.ok, "output": command.output,
                 "timed_out": command.timed_out, "seconds": round(command.seconds, 3), "shared_from": command.shared_from or None,
                 "reused_evidence": command.reused_evidence}
                for command in result.commands
            ],
        },
        "rules": rules,
        "violations": violations,
        "verification": _verification(config),
        "loosened": [{"what": item.what, "why": item.why, "date": item.date} for item in config.loosened],
        "trend": trend.history(history_root or config.root, moment, working_root=config.root) if with_trend else None,
        "stats": summary,
    }
