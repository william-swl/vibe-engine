from __future__ import annotations

import re
from collections.abc import Callable

from ..messages import tr
COMMENT_BAN = "engine:comment-ban"
NO_SUPPRESSION = "engine:no-suppression"
DOCSTRING_BAN = "engine:docstring-ban"

EXPLANATION_MESSAGE = (
    "Comments go stale. Fix any workaround first. Use names or functions to explain behavior and enforce constraints with tests, `vibe-engine rule ban` or `vibe-engine rule boundary`."
)
MARKER_MESSAGE = (
    "This comment marks unfinished or temporary work. Complete it now or report the issue and capture it with a failing test or `vibe-engine rule ban`."
)
DEAD_CODE_MESSAGE = "Remove commented-out code. Git retains the history."
SUPPRESSION_MESSAGE = (
    "Inline suppressions are prohibited. Fix the cause or document a project-specific rule change in engine.toml."
)

MARKER = re.compile(
    r"\b(todo|fixme|hack|xxx|workaround|temporary|temporarily|quick fix|for now)\b|临时|暂时|先这样|权宜|以后再",
    re.IGNORECASE,
)


def message_for(body: str, is_dead_code: Callable[[str], bool]) -> str:
    if MARKER.search(body):
        return tr(MARKER_MESSAGE)
    if is_dead_code(body):
        return tr(DEAD_CODE_MESSAGE)
    return tr(EXPLANATION_MESSAGE)
