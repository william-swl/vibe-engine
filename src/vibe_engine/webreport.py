from __future__ import annotations

import html
import json
import re
from pathlib import Path

from . import engine_dir, export, report_messages, runner
from .config import Config
from .messages import LANGUAGE

BUDGET = 6 * 1024 * 1024
CONTEXTS = (export.DEFAULT_CONTEXT, 1, 0)
DEFAULT_OUTPUT = ".engine/report.html"
TEMPLATE = Path(__file__).parent / "templates" / "report.html"
LOCALES = {"en": "en", "zh": "zh-CN"}
STATIC_TEXT = re.compile(r"\{\{(.+?)\}\}")


def _localize(page: str, catalog: dict[str, str], locale: str) -> str:
    head, marker, script = page.partition('<script type="application/json" id="data">')
    head = STATIC_TEXT.sub(lambda found: html.escape(catalog.get(found.group(1), found.group(1))), head)
    return head.replace("__LOCALE__", locale) + marker + script


def _embed(data: dict) -> str:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _compact(data: dict) -> None:
    messages: dict[str, int] = {}
    for violation in data["violations"]:
        violation["m"] = messages.setdefault(violation.pop("message"), len(messages))
        fix = violation["fix"]
        violation["fix"] = fix["applicability"] if fix else None
    data["messages"] = list(messages)


def build(config: Config) -> tuple[str, dict]:
    result = runner.run_check(config, "ci", with_commands=False, check_rules=False, with_mypy=True)
    language = LANGUAGE.get()
    catalog = report_messages.CHINESE if language == "zh" else {}
    page = _localize(TEMPLATE.read_text(encoding="utf-8"), catalog, LOCALES[language])
    for context in CONTEXTS:
        data = export.build(config, result, context=context, with_trend=True, with_health=True)
        data["report"] = {"context": context, "commands_skipped": bool(config.commands)}
        data["i18n"] = catalog
        data["locale"] = LOCALES[language]
        _compact(data)
        html = page.replace("__DATA__", _embed(data))
        if len(html.encode("utf-8")) <= BUDGET:
            break
    return html, data


def write(config: Config, output: str | None = None) -> tuple[Path, dict]:
    html, data = build(config)
    target = Path(output) if output else config.root / DEFAULT_OUTPUT
    if not target.is_absolute():
        target = Path.cwd() / target
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html, encoding="utf-8")
    if output is None:
        engine_dir.ensure_ignore(config.root)
    return target, data
