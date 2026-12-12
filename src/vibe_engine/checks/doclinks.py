from __future__ import annotations

import bisect
import html
import posixpath
import re
from collections.abc import Iterator
from pathlib import PurePosixPath
from urllib.parse import quote, unquote

from ..messages import tr
from ..config import Config
from ..files import all_files
from ..model import Fix, TextEdit, Violation

LINK = "docs:link"
ABSOLUTE = "docs:absolute-link"
GATES = ("hook", "commit", "ci")

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LIST = re.compile(r"^( *)(?:[-+*]|[0-9]{1,9}[.)])([ \t]{1,4})(?=\S)")
_QUOTE = re.compile(r"^(?: {0,3}>[ \t]?)+")
_OPAQUE = re.compile(r"<!--.*?(?:-->|\Z)|(?<![\\`])(?:\\\\)*(`+)(?!`).*?(?<!`)\1(?!`)", re.DOTALL)
_TITLE = r'''(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?'''
_DESTINATION = r"(?:<(?P<angle>[^<>\n]+)>|(?P<plain>(?:\\[^\n]|[^\s()<>\\]|\([^\s()<>]*\))+))"
_INLINE = re.compile(
    r"(?<!\\)\[(?P<label>(?:\\[^\n]|[^\[\]\\\n]|\n(?![ \t]*\n)|\[[^\[\]\n]*\])*)\]\([ \t]*"
    + _DESTINATION + _TITLE + r"[ \t]*\)"
)
_REFERENCE = re.compile(r"^ {0,3}\[[^\[\]\n]+\]:[ \t]*" + _DESTINATION + _TITLE + r"[ \t]*$", re.MULTILINE)
_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _blank(text: str) -> str:
    return re.sub(r"[^\n]", " ", text)


def _markdown(source: str) -> str:
    lines = []
    fence = ""
    depth = 0
    list_depth = 0
    list_indent = 0
    for line in source.splitlines(keepends=True):
        quote_prefix = _QUOTE.match(line)
        quote_depth = quote_prefix[0].count(">") if quote_prefix else 0
        body = line[quote_prefix.end() if quote_prefix else 0:].rstrip("\r\n")
        if quote_depth < depth:
            fence = ""
        if not fence and quote_depth != list_depth:
            list_indent = 0
            list_depth = quote_depth
        indent = len(body) - len(body.lstrip(" "))
        if not fence and body.strip() and indent < list_indent:
            list_indent = 0
        content = body[list_indent:] if list_indent else body
        marker = _LIST.match(body)
        if marker and indent < list_indent + 4 and not fence:
            list_indent = marker.end()
            content = body[list_indent:]
        match = _FENCE.match(content) if not fence or indent >= list_indent else None
        if fence:
            if quote_depth == depth and match and match[1].startswith(fence) and not match[2].strip():
                fence = ""
            lines.append(_blank(line))
        elif match and (match[1][0] == "~" or "`" not in match[2]):
            fence = match[1]
            depth = quote_depth
            lines.append(_blank(line))
        elif content.startswith(("    ", "\t")):
            lines.append(_blank(line))
        else:
            lines.append(line.replace("\r", " "))
    return _OPAQUE.sub(lambda match: _blank(match[0]), "".join(lines))


def _repo_path(parent: str, path: str) -> str | None:
    target = posixpath.normpath(posixpath.join(parent, path))
    if target == ".." or target.startswith(("../", "/")):
        return None
    return target


def _link_paths(rel: str, raw: str, roots: tuple[str, ...]) -> tuple[bool, tuple[str, ...], str] | None:
    value = html.unescape(_ESCAPE.sub(r"\1", raw))
    if value.startswith("//") or _SCHEME.match(value) or any(mark in value for mark in ("{", "}", "<", ">")):
        return None
    path, suffix = re.split(r"(?=[?#])", value, maxsplit=1) if "#" in value or "?" in value else (value, "")
    if not path:
        return None
    absolute = path.startswith("/")
    decoded = unquote(path.removeprefix("/") if absolute else path)
    if "\0" in decoded or "\\" in decoded:
        return None
    parents = roots if absolute else (posixpath.dirname(rel),)
    paths = tuple(dict.fromkeys(target for parent in parents if (target := _repo_path(parent, decoded)) is not None))
    raw_suffix = re.search(r"[?#].*$", raw) if suffix else None
    if raw_suffix and html.unescape(_ESCAPE.sub(r"\1", raw_suffix[0])) == suffix:
        return absolute, paths, raw_suffix[0]
    return absolute, paths, quote(suffix, safe="%/?#&=;:+,@!$'*-._~")


def _inline_links(text: str) -> Iterator[re.Match[str]]:
    for match in _INLINE.finditer(text):
        start, end = match.span("label")
        for inner in _INLINE.finditer(text, start, end):
            if inner.start() > start and text[inner.start() - 1] == "!":
                yield inner
        yield match


def _scan(rel: str, source: str, files: set[str], folders: set[str], roots: tuple[str, ...], strict: bool) -> list[Violation]:
    text = _markdown(source)
    newlines = [match.start() for match in re.finditer("\n", text)]
    violations = []
    references = list(_REFERENCE.finditer(text))
    inline = _inline_links(_REFERENCE.sub(lambda match: _blank(match[0]), text))
    for match in (*references, *inline):
        group = "angle" if match["angle"] is not None else "plain"
        start, end = match.span(group)
        raw = source[start:end]
        if text[start:end] != raw:
            continue
        found = _link_paths(rel, raw, roots)
        if found is None:
            continue
        absolute, paths, suffix = found
        existing = tuple(path for path in paths if path in files or path in folders)
        line = bisect.bisect_left(newlines, start) + 1
        if not absolute and not existing:
            violations.append(Violation(LINK, rel, line, tr("Missing relative link target `{0}`. Update the link or restore the target.").format(raw), raw, related=paths))
        if absolute and (existing or strict):
            fix = None
            if len(existing) == 1:
                target = existing[0]
                relative = posixpath.relpath(target, posixpath.dirname(rel) or ".")
                if target in folders:
                    relative += "/"
                replacement = quote(relative, safe="/") + suffix
                fix = Fix("safe", tr("Use `{0}`").format(replacement), TextEdit(start, raw, replacement, source))
                message = tr("Root link `{0}` can use `{1}`.").format(raw, replacement)
            elif existing:
                message = tr("Multiple targets for root link `{0}`: {1}. Confirm the target and use a relative path.").format(raw, tr(', ').join(existing))
            else:
                message = tr("Missing target for root link `{0}`. Check site routing or use a relative path.").format(raw)
            violations.append(Violation(ABSOLUTE, rel, line, message, raw, fix))
    return violations


def check(config: Config) -> tuple[list[Violation], list[str], set[str]]:
    root = config.root.resolve()
    files = {rel for rel in all_files(root, config.staged_paths) if (path := root / rel).is_file() and path.resolve() == path}
    folders = {parent.as_posix() for rel in files for parent in PurePosixPath(rel).parents}
    roots = (".", *(folder for folder in config.docs.paths if folder != "." and folder in folders))
    docs = {path for path in files if config.docs.covers(path)}
    violations = []
    errors = []
    for rel in sorted(docs):
        try:
            source = (root / rel).read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as error:
            errors.append(tr("Cannot read document {0}: {1}").format(rel, error))
            continue
        violations += _scan(rel, source, files, folders, roots, config.docs.absolute == "ban")
    return violations, errors, docs
