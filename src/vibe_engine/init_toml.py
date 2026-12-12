from __future__ import annotations

import json
import re
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from .messages import tr
from .config import ConfigError, tomllib

HEADER = re.compile(r'(?m)^[ \t]*\[\[?[^\]\n]+\]\]?[^\n]*(?:\n|$)')


def _complete(text: str) -> bool:
    try:
        tomllib.loads(text)
    except ValueError:
        return False
    return True


def _headers(text: str) -> list[re.Match[str]]:
    return [match for match in HEADER.finditer(text) if _complete(text[:match.start()])]


def _value(value: Any) -> str:
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(key)} = {_value(item)}" for key, item in value.items()) + " }"
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_value(item) for item in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def _replacement(original: str, value: Any) -> str:
    if not isinstance(value, list) or "\n" not in original or "#" not in original:
        return _value(value)
    tokens = re.compile(r"\"(?:\\.|[^\"\\])*\"|'[^']*'|(?P<comment>#[^\r\n]*)", re.DOTALL)
    notes = [match.group("comment") for match in tokens.finditer(original) if match.group("comment") is not None]
    if not notes:
        return _value(value)
    newline = "\r\n" if "\r\n" in original else "\n"
    lines = ["[", *(f"  {note}" for note in notes), *(f"  {_value(item)}," for item in value), "]"]
    return newline.join(lines)


def _section_span(text: str, section: str, headers: list[re.Match[str]]) -> tuple[int, int] | None:
    table = re.compile(rf'^[ \t]*\[[ \t]*(?:{section}|"{section}"|\'{section}\')[ \t]*\]')
    for index, header in enumerate(headers):
        if section and table.match(header.group()):
            end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
            return header.end(), end
    return None


def _replace_assignment(
    text: str, key: str, value: Any, start: int, end: int, expected: dict[str, Any],
) -> str | None:
    plain = re.escape(key)
    if "." in key:
        parent, child = key.split(".", 1)
        plain = rf'{parent}[ \t]*\.[ \t]*(?:{child}|"{child}"|\'{child}\')'
    assignment = re.compile(rf'(?m)^[ \t]*(?:{plain}|"{re.escape(key)}"|\'{re.escape(key)}\')[ \t]*=[ \t]*')
    body = text[start:end]
    for match in assignment.finditer(body):
        offset = start + match.end()
        if not _complete(text[:start + match.start()]):
            continue
        for index, character in enumerate(text[offset:end] + "\n", offset):
            if character not in "#\n" or not _complete(text[:index]):
                continue
            last = len(text[:index].rstrip(" \t\r"))
            changed = text[:offset] + _replacement(text[offset:last], value) + text[last:]
            if _complete(changed) and tomllib.loads(changed) == expected:
                return changed
    return None


def set_key(text: str, section: str, key: str, value: Any) -> str:
    before = tomllib.loads(text)
    expected = before.setdefault(section, {}) if section else before
    if expected.get(key) == value:
        return text
    expected[key] = value
    headers = _headers(text)
    span = _section_span(text, section, headers)
    if span is not None:
        start, end = span
    else:
        if section and section not in tomllib.loads(text):
            return text.rstrip() + f"\n\n[{section}]\n{key} = {_value(value)}\n"
        start, end = 0, headers[0].start() if headers else len(text)
        if section:
            key = f"{section}.{key}"
    replacement = _replace_assignment(text, key, value, start, end, before)
    if replacement is not None:
        return replacement
    insertion = f"{key} = {_value(value)}\n"
    prefix = text[:start]
    changed = prefix + ("\n" if prefix and not prefix.endswith("\n") else "") + insertion + text[start:]
    if _complete(changed) and tomllib.loads(changed) == before:
        return changed
    if not section or "." not in key or section not in before:
        raise ConfigError(tr("Cannot safely edit {0}. Adjust it in engine.toml.").format(key))
    if re.search(rf'(?m)^\s*(?:{section}|"{section}"|\'{section}\')\s*=', text):
        return set_key(text, "", section, before[section])
    raise ConfigError(tr("Cannot safely edit {0}. Adjust it in engine.toml.").format(key))


def remove_command(text: str, name: str) -> str:
    data = tomllib.loads(text)
    data["command"] = [item for item in data["command"] if item["name"] != name]
    if not data["command"]:
        del data["command"]
    headers = _headers(text)
    for index, header in enumerate(headers):
        if not re.match(r'^\s*\[\[\s*(?:command|"command"|\'command\')\s*\]\]', header.group()):
            continue
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        entries = tomllib.loads(text[header.start():end]).get("command", [])
        if entries and entries[0].get("name") == name:
            lines = text[header.end():end].splitlines(keepends=True)
            while lines and (not lines[-1].strip() or lines[-1].lstrip().startswith("#")):
                end -= len(lines.pop())
            changed = text[:header.start()] + text[end:]
            if tomllib.loads(changed) == data:
                return changed
    if "command" in data:
        return set_key(text, "", "command", data["command"])
    if re.search(r"(?m)^\s*command\s*=", text):
        return set_key(text, "", "command", [])
    raise ConfigError(tr("Cannot safely remove command {0}. Adjust it in engine.toml.").format(name))


def read_config_text(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", newline="") as source:
            return source.read()
    except (OSError, UnicodeError) as error:
        raise ConfigError(tr("Cannot read engine.toml: {0}").format(error)) from error
