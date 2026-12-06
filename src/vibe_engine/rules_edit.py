from __future__ import annotations

import json
import re
from pathlib import Path

from .config import (
    CONFIG_NAME,
    DEFAULT_LANG,
    PRESET_PREFIX,
    BannedApi,
    Boundary,
    ConfigError,
    load_config,
    parse_config,
    parse_shared,
    shared_path,
    tomllib,
)
from .files import write_atomic


_TOML_STRING = (
    r'"""(?:\\[\s\S]|"(?!"")|[^"\\])*"{3,5}' r"|'''(?:'(?!'')|[^'])*'{3,5}"
    r'|"(?:\\[^\n]|[^"\\\n])*"' r"|'[^'\n]*'"
)
_TOML_COMMENT = r"#[^\r\n]*"
_TOML_TOKEN = re.compile(_TOML_STRING + "|" + _TOML_COMMENT + r"|\bextends\b|[\[\]{}]")
_EXTENDS_ARRAY = re.compile(r"[ \t]*=[ \t]*\[((?:" + _TOML_STRING + "|" + _TOML_COMMENT + r"|[\s,])*)\]")
_EXTENDS_ENTRY = re.compile(_TOML_STRING + "|" + _TOML_COMMENT + "|,")


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _quote_all(values: list[str]) -> str:
    return "[" + ", ".join(_quote(value) for value in values) + "]"


def _append(root: Path, block: list[str], shared: str | None = None) -> None:
    if shared:
        _append_shared(root, block, shared)
        return
    path = root / CONFIG_NAME
    updated = path.read_text(encoding="utf-8").rstrip("\n") + "\n\n" + "\n".join(block) + "\n"
    parse_config(updated, root)
    write_atomic(path, updated)


def _extends_location(text: str) -> tuple[re.Match[str] | None, int]:
    depth = 0
    for token in _TOML_TOKEN.finditer(text):
        value = token[0]
        if depth == 0 and (value == "[" or value == "extends" or value.startswith(("'", '"'))):
            line = text.rfind("\n", 0, token.start()) + 1
            if not text[line:token.start()].strip():
                if value == "[":
                    return None, line
                array = _EXTENDS_ARRAY.match(text, token.end())
                if array and (value == "extends" or "extends" in tomllib.loads(f"{value} = []")):
                    return array, line
        if value in ("[", "{"):
            depth += 1
        elif value in ("]", "}"):
            depth -= 1
    return None, len(text)


def _with_extends(text: str, ref: str) -> str:
    entry = _quote(ref)
    if ref in tomllib.loads(text).get("extends", []):
        return text
    found, cut = _extends_location(text)
    if found is None:
        prefix = text[:cut]
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        return prefix + f"extends = [{entry}]\n\n" + text[cut:]
    inner = found[1]
    if "\n" not in inner:
        prefix = inner.rstrip().rstrip(",")
        joined = f"{prefix}, {entry}" if prefix.strip() else entry
    else:
        tokens = [token for token in _EXTENDS_ENTRY.finditer(inner) if not token[0].startswith("#")]
        if tokens and tokens[-1][0] != ",":
            stop = tokens[-1].end()
            inner = inner[:stop] + "," + inner[stop:]
        closing_line = inner.rsplit("\n", 1)[-1]
        closing_indent = closing_line[:len(closing_line) - len(closing_line.lstrip(" \t"))]
        joined = inner.rstrip() + f"\n{closing_indent}    {entry},\n{closing_indent}"
    return text[:found.start(1)] + joined + text[found.end(1):]


def _append_shared(root: Path, block: list[str], ref: str) -> None:
    if ref.startswith(PRESET_PREFIX):
        raise ConfigError("内置清单是只读的，--shared 要写一个文件路径")
    target = shared_path(ref, root)
    previous = target.read_text(encoding="utf-8") if target.is_file() else None
    candidate = (previous.rstrip("\n") + "\n\n" if previous else "") + "\n".join(block) + "\n"
    parse_shared(candidate, ref, load_config(root).languages)
    config_path = root / CONFIG_NAME
    updated = _with_extends(config_path.read_text(encoding="utf-8"), ref)
    write_atomic(target, candidate)
    try:
        if ref not in parse_config(updated, root).extends:
            raise ConfigError(f"extends 未加入 {ref}")
        write_atomic(config_path, updated)
    except (ConfigError, OSError):
        if previous is None:
            target.unlink(missing_ok=True)
        else:
            write_atomic(target, previous)
        raise


def _next_steps(rule: str) -> str:
    return (
        f"已添加规则 {rule}。运行 `vibe-engine check` 查看存量；"
        f"修不完的用 `vibe-engine baseline --rule {rule}` 记入基线。"
    )


def _validate_banned_options(form: str, name: str | None, names: list[str] | None) -> None:
    if form == "pattern" and not name:
        raise ConfigError("--pattern 必须同时写 --name，作为规则名")
    if form != "pattern" and name:
        raise ConfigError("--name 只能和 --pattern 一起用")
    if names and form != "import":
        raise ConfigError("--names 只能和 --import 一起用")


def add_banned(
    root: Path,
    api: str | None,
    why: str,
    instead: str,
    paths: list[str],
    except_paths: list[str],
    lang: str = DEFAULT_LANG,
    *,
    command: str | None = None,
    pattern: str | None = None,
    name: str | None = None,
    module: str | None = None,
    names: list[str] | None = None,
    call: str | None = None,
    bad: str = "",
    good: str = "",
    shared: str | None = None,
) -> str:
    targets = (("api", api), ("command", command), ("pattern", pattern), ("import", module), ("call", call))
    chosen = [(form, value) for form, value in targets if value]
    if len(chosen) != 1:
        raise ConfigError("要禁用的目标必须恰好写一种：API 名、--command、--pattern、--import 或 --call")
    form, value = chosen[0]
    _validate_banned_options(form, name, names)
    rule_name = name or value
    config = load_config(root)
    candidate = BannedApi(
        api=rule_name,
        why=why,
        instead=instead,
        paths=tuple(paths),
        except_paths=tuple(except_paths),
        lang=lang,
        form=form,
        pattern=value if form == "pattern" else "",
        names=tuple(names or ()),
        bad=bad,
        good=good,
    )
    if any(item.scope == candidate.scope for item in config.banned):
        return f"规则已存在：banned:{rule_name}"
    block = ["[[banned]]", f"{form} = {_quote(value)}"]
    if form == "pattern":
        block.append(f"name = {_quote(rule_name)}")
    if names:
        block.append(f"names = {_quote_all(names)}")
    block += [f"why = {_quote(why)}", f"instead = {_quote(instead)}"]
    if lang != DEFAULT_LANG:
        block.append(f"lang = {_quote(lang)}")
    if paths:
        block.append(f"paths = {_quote_all(paths)}")
    if except_paths:
        block.append(f"except_paths = {_quote_all(except_paths)}")
    block += _examples(bad, good)
    _append(root, block, shared)
    return _next_steps(f"banned:{rule_name}")


def _examples(bad: str, good: str) -> list[str]:
    return [*([f"bad = {_quote(bad)}"] if bad else []), *([f"good = {_quote(good)}"] if good else [])]


def add_boundary(
    root: Path,
    source: str,
    forbidden: list[str],
    why: str,
    instead: str,
    lang: str = DEFAULT_LANG,
    bad: str = "",
    good: str = "",
    shared: str | None = None,
) -> str:
    config = load_config(root)
    candidate = Boundary(source, tuple(forbidden), why, instead, lang=lang)
    if any(item.scope == candidate.scope for item in config.boundaries):
        return f"规则已存在：boundary:{source}"
    block = [
        "[[boundary]]",
        f"source = {_quote(source)}",
        f"forbidden = {_quote_all(forbidden)}",
        f"why = {_quote(why)}",
        f"instead = {_quote(instead)}",
    ]
    if lang != DEFAULT_LANG:
        block.append(f"lang = {_quote(lang)}")
    block += _examples(bad, good)
    _append(root, block, shared)
    return _next_steps(f"boundary:{source}")


def add_guidance(root: Path, rule: str, instead: str) -> str:
    config = load_config(root)
    if any(item.rule == rule for item in config.guidance):
        return f"{rule} 已有本仓做法，直接改 {CONFIG_NAME} 里对应的 [[guidance]]。"
    _append(root, ["[[guidance]]", f"rule = {_quote(rule)}", f"instead = {_quote(instead)}"])
    return f"已为 {rule} 补充本仓做法，之后这条规则的报错都会带上它。"
