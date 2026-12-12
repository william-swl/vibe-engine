# `.gitignore` 命令行原型

`vibe-engine init` 首次接入时，在现有结果列表中显示导入结果。`--no-gitignore` 跳过导入。`vibe-engine ignore` 在仓库任意目录运行，可加 `--root PATH`。英文为新增命令的默认语言。`--ui-lang zh` 临时切换为中文，`git config --local vibe-engine.language zh` 持久保存仓库偏好。终端输出使用现有字体和配色，建议的规则及命中路径分两行，以适应窄窗口。

确认框与 `init` 一样使用 prompt_toolkit：按 `y` 写入，按 `n`、Esc 或 Ctrl+C 取消，直接按 Enter 采用默认的“不写入”；提示行保持 `[y/N]` 形式。

## English

```text
$ vibe-engine init
Added 7 common rules to .gitignore.

$ vibe-engine ignore
Suggested .gitignore rules
  /web/node_modules/
    Found web/node_modules/package-a/package.json
  /.env.local
    Found .env.local
Add these rules to .gitignore? [y/N] y
Added 2 rules to .gitignore.
```

| State | Output |
| --- | --- |
| No suggestions | `No missing .gitignore rules found.` |
| Declined or blank reply | `Cancelled. No rules written.` |
| Non-interactive preview | `Run vibe-engine ignore --apply to add these rules.` |
| Outside a Git worktree | `Run this command in a Git worktree or pass --root PATH.` |
| `.gitignore` edited during confirmation | `.gitignore changed during confirmation. Run vibe-engine ignore again.` |
| `.gitignore` cannot be edited | `The root .gitignore must be a regular file.` |

## 中文

```text
$ vibe-engine init
已向 .gitignore 导入 7 条常见规则。

$ vibe-engine ignore --ui-lang zh
建议添加的 .gitignore 规则
  /web/node_modules/
    发现 web/node_modules/package-a/package.json
  /.env.local
    发现 .env.local
将这些规则写入 .gitignore？[y/N] y
已向 .gitignore 添加 2 条规则。
```

| 状态 | 输出 |
| --- | --- |
| 无建议 | `未发现缺失的 .gitignore 规则。` |
| 拒绝或直接回车 | `已取消，未写入规则。` |
| 非交互预览 | `运行 vibe-engine ignore --apply 即可导入这些规则。` |
| 当前不在 Git 工作树 | `请在 Git 工作树中运行此命令，或指定 --root PATH。` |
| 确认时 `.gitignore` 被修改 | `.gitignore 在确认期间已变更，请重新运行 vibe-engine ignore。` |
| `.gitignore` 无法编辑 | `仓库根目录的 .gitignore 必须是普通文件。` |
