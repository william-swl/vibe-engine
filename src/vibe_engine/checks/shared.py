from __future__ import annotations

import re
from collections.abc import Callable

COMMENT_BAN = "engine:comment-ban"
NO_SUPPRESSION = "engine:no-suppression"
DOCSTRING_BAN = "engine:docstring-ban"

EXPLANATION_MESSAGE = (
    "禁止注释：注释不可执行、容易过时。不要只删掉这一行而保留它所辩解的做法。"
    "它在解释一个绕路或例外：先把那个做法改对。"
    "它在说明代码做什么：用改名或拆函数让代码自己说清楚。"
    "它在提醒“这里不能改”：把约束写成测试，或用 `vibe-engine rule ban` / `vibe-engine rule boundary` 写成规则。"
)
MARKER_MESSAGE = (
    "这条注释标记了一个未完成或临时的做法。现在把它做完或改对；"
    "做不完就告诉用户，并把它写成会失败的测试或 `vibe-engine rule ban`，不要留言了事。"
)
DEAD_CODE_MESSAGE = "这是被注释掉的代码：直接删除，历史在 git 里。"
SUPPRESSION_MESSAGE = (
    "禁止就地屏蔽检查：修复根因。若这条规则确实不适用于本仓，在 engine.toml 里调整规则并说明原因，让改动可被审查。"
)

MARKER = re.compile(
    r"\b(todo|fixme|hack|xxx|workaround|temporary|temporarily|quick fix|for now)\b|临时|暂时|先这样|权宜|以后再",
    re.IGNORECASE,
)


def message_for(body: str, is_dead_code: Callable[[str], bool]) -> str:
    if MARKER.search(body):
        return MARKER_MESSAGE
    if is_dead_code(body):
        return DEAD_CODE_MESSAGE
    return EXPLANATION_MESSAGE
