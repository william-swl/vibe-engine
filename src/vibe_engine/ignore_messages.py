from __future__ import annotations

from gettext import NullTranslations
from pathlib import Path

from .files import git

CHINESE = {
    "Suggested .gitignore rules": "建议添加的 .gitignore 规则",
    "Found {path}": "发现 {path}",
    "Add these rules to .gitignore? [y/N] ": "将这些规则写入 .gitignore？[y/N] ",
    "Added {count} rule to .gitignore.": "已向 .gitignore 添加 {count} 条规则。",
    "Added {count} common rule to .gitignore.": "已向 .gitignore 导入 {count} 条常见规则。",
    "No missing .gitignore rules found.": "未发现缺失的 .gitignore 规则。",
    "Cancelled. No rules written.": "已取消，未写入规则。",
    "Run vibe-engine ignore --apply to add these rules.": "运行 vibe-engine ignore --apply 即可导入这些规则。",
    "Run this command in a Git worktree or pass --root PATH.": "请在 Git 工作树中运行此命令，或指定 --root PATH。",
    ".gitignore changed during confirmation. Run vibe-engine ignore again.": ".gitignore 在确认期间已变更，请重新运行 vibe-engine ignore。",
    "The root .gitignore must be a regular file.": "仓库根目录的 .gitignore 必须是普通文件。",
    "Could not scan Git ignore rules ({error}).": "无法扫描 Git 忽略规则（{error}）。",
    "Could not update .gitignore ({error}).": "无法更新 .gitignore（{error}）。",
}


class ChineseTranslations(NullTranslations):
    def gettext(self, message: str) -> str:
        return CHINESE[message]

    def ngettext(self, singular: str, plural: str, n: int) -> str:
        return self.gettext(singular)


def translations(root: Path, preference: str | None = None) -> NullTranslations:
    if preference is None:
        result = git(root, "config", "--local", "--get", "vibe-engine.language")
        preference = result.stdout.strip() if result.returncode == 0 else "en"
    return ChineseTranslations() if preference == "zh" else NullTranslations()
