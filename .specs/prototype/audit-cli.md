# CLI 交互原型

沿用终端主题、字号和行高。每个字段单独一行，明细缩进两格。窄屏自然换行，长路径与命令不截断。错误带文字，深浅色均无需依赖颜色判断。JSON 字段、规则 ID 和外部工具输出保持原样。

界面语言优先级：`--ui-lang en|zh` > 环境变量 `VIBE_ENGINE_UI_LANG` > `git config vibe-engine.language`（一次合并查询，local 覆盖 global）> `LC_ALL` > `LC_MESSAGES` > `LANG` > 英文。`zh*` 的 Locale 视为中文。`--version` 不查 git；仓库外且没有全局 git 配置时也不查 git。ignore 的临时语言选项也统一为 `--ui-lang`；`rule --lang` 仍表示编程语言。

英文界面只用半角标点，中文界面使用全角标点。列表分隔、冒号和括号都随界面语言切换。写入文件或 Git 的内容（`[[loosened]] what`、`[[guidance]]`、Agent 配置文案、提交信息）固定使用英文，不随界面语言变化。

## 接入预览

```text
$ vibe-engine init --dry-run
Project  /work/app
Mode     First setup
Files
  engine.toml
  .gitignore
  .engine/baseline.json
  .githooks/pre-commit
  .github/workflows/vibe-engine.yml
Commands pending trial
  python -m pytest
Preview only. No changes made.

$ vibe-engine init --dry-run --ui-lang zh
项目  /work/app
模式  首次接入
文件
  engine.toml
  .gitignore
  .engine/baseline.json
  .githooks/pre-commit
  .github/workflows/vibe-engine.yml
待试跑命令
  python -m pytest
仅预览，未写入变更。
```

按实际配置列出目标，含 Agent 文件和 Git 配置。实际执行沿用同样的项目、模式和命令信息，先展示再写入。

| 状态 | English | 中文 |
|---|---|---|
| 克隆 | Activate local hooks | 激活本地钩子 |
| 已接入 | Reconfigure project | 重新配置项目 |
| 跳过 | No project commands will run. | 不执行仓库命令。 |
| 确认 | Apply these changes? [y/N] | 应用以上变更？[y/N] |
| 取消 | Cancelled. | 已取消。 |
| 无变更 | No changes needed. | 无需变更。 |
| 失败 | Cannot read engine.toml | 无法读取 engine.toml |

## 文件选择、修复和检查

```text
$ cd /work/app/src
$ vibe-engine fix --path a.py
Ambiguous path: a.py
  ./a.py
  /work/app/a.py

$ vibe-engine fix --path a.py --ui-lang zh
路径有歧义：a.py
  ./a.py
  /work/app/a.py

$ vibe-engine fix --path ./a.py --dry-run
ruff:F401
  /work/app/.venv/bin/python -m ruff check --fix --select F401 --force-exclude --no-unsafe-fixes --exit-zero -- src/a.py
```

预览从项目根目录执行的命令。ShellCheck 同时显示补丁应用方式。实际参数以当前工具、批次和配置为准。

| 状态 | English | 中文 |
|---|---|---|
| 空参数 | --rule cannot be blank. | --rule 不能为空。 |
| 越界 | Path outside project | 路径超出项目范围 |
| 无修复 | No safe fixes available. | 没有可以安全自动修复的违规。 |
| 快照回退 | Using local .engine/baseline.json. CI may differ. Stage the baseline to include it. | 本次使用本地 .engine/baseline.json，CI 结果可能不同。请暂存基线以纳入提交。 |
| 帮助 | --ui-lang {en,zh}  Interface language | --ui-lang {en,zh}  界面语言 |

## 顶层帮助

按分组列出公开子命令，每条附一句说明，说明直接取自子命令的 `help`。命令名列按全部命令中最长的命令名统一对齐。

```text
$ vibe-engine --help
usage: vibe-engine [-h] [--version] [--ui-lang {en,zh}] COMMAND ...

Run consistent checks in every repository

options:
  -h, --help         show this help message and exit
  --version          show program's version number and exit
  --ui-lang {en,zh}  Interface language

Daily use
  init           Set up or update project checks
  check          Check for violations beyond the baseline
  fix            Apply safe fixes and recheck
  verify         Run a verification or list pending checks
  doctor         Inspect languages, file counts and tools

Rules and baselines
  rule           Turn a correction into a rule
  rules          List enforcement, counts and examples for project rules
  baseline       Record existing violations
  guard          Check baseline growth against a Git ref
  feedback       Record feedback on a rule

Reports
  report         Generate a standalone HTML report
  stats          Report hook outcomes, fixes and output volume
  graph          Print the import graph as Mermaid
  commands       Try project commands. Save them with --apply.

Workflow and maintenance
  git            Manage branches, worktrees and delivery
  deps           Dependency management
  install-hooks  Install user-level hooks for all projects
  uninstall      Preview removal of project integration
  ignore         Suggest .gitignore rules for untracked files

Internal
  hook           Internal agent hooks

Run vibe-engine <command> --help for usage.
```

中文模式下，分组标题和说明用中文，命令名不变。说明列按显示宽度对齐；`usage:`、`options:`、`positional arguments:`、`-h` 和 `--version` 的说明也随界面语言切换，换行续行按显示宽度对齐。

```text
$ vibe-engine --help --ui-lang zh
用法: vibe-engine [-h] [--version] [--ui-lang {en,zh}] COMMAND ...

让每个仓都过同一套确定性检查

选项:
  -h, --help         显示帮助并退出
  --version          显示版本号并退出
  --ui-lang {en,zh}  界面语言

日常使用
  init           在一个仓里接入配置和三个关卡，可重复运行
  check          运行检查，只拦基线之外的新增违规
  ...
```

```text
$ vibe-engine check --help --ui-lang zh
用法: vibe-engine check [-h] [--root ROOT] [--verbose]
                        [--gate {hook,commit,ci}] [--all] [--no-limit]
                        [--format {text,json}] [--context CONTEXT] [--trend]
                        [--ui-lang {en,zh}]

选项:
  -h, --help            显示帮助并退出
  ...
```

续行缩进按 `用法: ` 的显示宽度（6 列）计算，而不是按字符数 4。


## 接入向导

在同一个全屏界面里完成。第一行显示页码和分组，最后一行是按键提示。只有在 Review 页确认后才写入文件。

```text
Project setup  2/4  Project workflow
› (●) Git delivery · Local merge                   current
  ( ) Git delivery · Pull request                  recommended
  ( ) Git delivery · Off
  [✎] Remote and base branch     origin / main
  (●) Development plans · Local only               current
  [✎] Plan directory              .specs/plans/
  [✎] Markdown paths              README.md, docs  · turn on "Check Markdown links" first

↑↓ move · Space toggle · Enter edit
Enter Next · Esc back · Ctrl+C cancel
```

- 编辑项用 `[✎]` 标记，右侧显示当前值。光标停在编辑项上时，Space 或 Enter 打开下面的行内输入框。在输入框里按 Enter 保存；多字段编辑时按 Esc 回到上一个字段并保留已填内容，在第 1 个字段按 Esc 才放弃整次编辑。
- 编辑项依赖的开关没有打开时，该行显示为灰色，并在行尾说明原因（如 `turn on "Check Markdown links" first`）；Git 或开发计划为 Off 时同理。光标停在这类不可编辑的行上时，底栏只显示 `↑↓ move`，不提示 `Space edit`。
- 行尾标注来源：`current` 表示已有配置，`recommended` 表示工具新推荐；两者一致时不标。
- 在第 1 页按 Esc，底栏改为 `Already on the first page · Ctrl+C cancel`。

行内编辑：

```text
  [✎] Remote and base branch     origin / main
      Base branch   ▏main
      Enter save · Esc back
```

最后一页 Review 汇总全部变更、放宽理由和命令试跑：

```text
Project setup  4/4  Review
Changes
  Enabled  Project workflow · Git delivery · Pull request
  Off      General rules · Ban inline suppressions (no_suppression)
Installation
  Git workflow: Pull request · origin/main. Install pre-push.
  CI: Create template if missing.
Checks to be relaxed
  rules.no_suppression off
  Reason ▏_______________________________  (required)
Commands
› [x] Run project commands in this trusted project
      python -m pytest

↑↓ move · Space toggle · PgUp/PgDn · Home/End scroll
Enter Apply · Esc back · Ctrl+C cancel
```

- 进入 Review 时默认聚焦 Reason；此时底栏第一行是 `↑↓ move · PgUp/PgDn · Home/End scroll`，按空格输入理由，不会误切换命令。
- 按 `↓` 切到命令勾选行时，Reason 行仍显示并保留已填内容；空格切换勾选，底栏显示 `↑↓ move · Space toggle · PgUp/PgDn · Home/End scroll`。
- `PgUp`/`PgDn` 按窗口高度翻页，`Home`/`End` 到顶/底；Review 默认从顶部开始显示，变更很多时也能滚回 `Changes` 和 `Installation`。
- 有放宽项而理由为空时按 Enter，理由框下方提示 `Enter a reason or press Esc to go back.`，不退出。
- 没有安装变更、放宽项或命令时，对应分组不显示；全空时显示 `No changes needed.`。

| 状态 | English | 中文 |
|---|---|---|
| 编辑项 | Remote and base branch | 远端与基准分支 |
| 依赖未满足 | turn on "Check Markdown links" first | 先打开“检查 Markdown 链接” |
| 来源 | current / recommended | 当前 / 推荐 |
| 首页 Esc | Already on the first page · Ctrl+C cancel | 已在第一页 · Ctrl+C 取消 |
| 理由必填 | Enter a reason or press Esc to go back. | 请填写理由，或按 Esc 返回。 |
| 应用 | Enter Apply | Enter 应用 |
| 编辑保存 | Enter save · Esc cancel | Enter 保存 · Esc 取消 |
| 编辑回退 | Enter save · Esc back | Enter 保存 · Esc 返回 |
| 滚动 | ↑↓ move · PgUp/PgDn · Home/End scroll | ↑↓ 移动 · PgUp/PgDn · Home/End 滚动 |
| 激活克隆 | Existing project. Activate local Git and agent hooks and check the environment? [y/N] | 已接入的项目。激活本地 Git 与 Agent 钩子并检查环境？[y/N] |
| 暂不激活 | Nothing changed. Run vibe-engine init --advanced to reconfigure. | 未做任何变更。要重新配置请运行 vibe-engine init --advanced。 |


## 检查结果

违规按文件分组，组与组之间空一行，代码行缩进四格。在 TTY 且未设置 `NO_COLOR` 时才上色：路径加粗，规则 ID 青色，`Failed`/`Timed out` 红色，`Warning` 黄色，`Passed` 绿色，代码行暗色。颜色只起强调作用，去掉颜色后信息不变。重定向、管道、`--format json`、Agent 钩子输出一律不带颜色。

```text
$ vibe-engine check
src/app/api.py:12 [ruff:BLE001] Do not catch blind exception: `Exception`
    except Exception:
src/app/api.py:40 [engine:comment-ban] Ordinary comments are banned
    # retry later

tests/test_api.py:8 [banned:time.sleep] time.sleep slows tests
    time.sleep(1)

… 57 more findings not shown. Use --no-limit to list every new finding, --all to include baseline entries, --format json for tooling, or vibe-engine report for an HTML page.
By rule: ruff:BLE001 ×31, engine:comment-ban ×20, banned:time.sleep ×9
Failed checks: 60 new findings, 0 in baseline
```

- 默认最多显示 60 条新增。`--no-limit` 只取消上限，仍只列新增；`--all` 才把基线存量一起列出，两者都不设上限。
- 中文：`… 另有 57 条未显示。用 --no-limit 查看全部新增违规，--all 连同基线存量一起列出，--format json 供工具读取，或用 vibe-engine report 生成 HTML 页面。`
- 老仓清理旧债时用 `--all`；只想看完这轮新增时用 `--no-limit`。

## 环境诊断表格

列宽按显示宽度计算，全角字符算两列，中英文都对齐；表头与内容使用同一列宽。

```text
Tools
  Tool        Status  Version / path or notes
  ruff        Ready   0.17.6
  ast-grep    Ready   0.51.3 (~/proj/app/.venv/bin/ast-grep)

Codex hook review
  Hooks: Enabled. Project trust: Trusted
  Scope    Event             Review state
  project  Stop              Unreviewed
  user     SessionStart      Unreviewed
```

```text
工具
  工具        状态  版本 / 路径或说明
  ruff        可用  0.17.6
  ast-grep    可用  0.51.3（~/proj/app/.venv/bin/ast-grep）
```

## 中断与错误

所有提示都是一行，写到 stderr，不打印 Python 堆栈。

| 状态 | 退出码 | English | 中文 |
|---|---|---|---|
| Ctrl+C（任意命令） | 130 | Cancelled. | 已取消。 |
| 取消放宽或安装确认 | 130 | Cancelled. | 已取消。 |
| 文件读写失败 | 1 | vibe-engine: Cannot write .engine/baseline.json: Permission denied | vibe-engine：无法写入 .engine/baseline.json：Permission denied |
| 配置错误 | 2 | vibe-engine: Cannot safely edit ruff.select. Adjust it in engine.toml. | vibe-engine：无法安全地编辑 ruff.select，请在 engine.toml 中调整这一项。 |
| 参数类型 | 2 | vibe-engine init: error: argument --probe-timeout: Timeout must be a positive integer in seconds | vibe-engine init: error: argument --probe-timeout: 时限必须是正整数（秒） |

`hook` 子命令保留原有退出码，Agent 依赖这些退出码。
