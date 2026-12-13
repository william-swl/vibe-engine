# 命令

界面默认使用英文。`vibe-engine --ui-lang zh init` 和 `vibe-engine init --ui-lang zh` 都只切换本次界面。用 `git config --local vibe-engine.language zh` 保存仓库偏好。优先级从高到低依次为命令行 `--ui-lang`、环境变量 `VIBE_ENGINE_UI_LANG`、`git config vibe-engine.language`、系统 `LC_ALL` / `LC_MESSAGES` / `LANG`（`zh*` 视为中文）、英文默认值。语言探测只执行一次 `git config --get`；`--version` 和仓库外没有全局 git 配置时不启动 git。规则中的 `--lang` 仍传入编程语言。

每条命令都可以用 `--help` 查看完整参数。支持 `--root` 的子命令可显式指定项目根目录，例如 `vibe-engine check --root ./project`。检查命令默认向上查找最近的 `engine.toml`。`init` 在当前 Git 工作树内查找已有配置，首次接入默认使用 Git 根目录；无 Git 且无配置时使用当前目录。指定 `--root` 可以独立接入子项目。

```mermaid
flowchart TD
    CE(["vibe-engine"]) --> S["接入与环境<br/>init · uninstall · install-hooks · doctor · commands · ignore"]
    CE --> C["检查<br/>check · fix"]
    CE --> B["基线<br/>baseline · guard"]
    CE --> R["规则<br/>rule · rules"]
    CE --> V["验证<br/>verify"]
    CE --> O["观察<br/>report · stats · feedback"]
    CE --> H["供 agent 调用<br/>hook"]
```

## 接入与环境

### init

先运行 `vibe-engine init --dry-run` 查看目标项目、模式、可能写入的文件和待试跑命令。首次接入、激活已有克隆、重新配置会分别显示。预览不执行仓库命令，试跑能否通过以实际接入为准。

在一个仓里配置语言规则和钩子，接入通过试跑的项目命令，记录基线，最后输出环境诊断及完整检查结果。同时生成 GitHub Actions 工作流，默认固定本机版本。

| 选项 | 作用 |
| --- | --- |
| `--baseline` / `--no-baseline` | 默认记录首次存量和新启用规则的存量，用 `--no-baseline` 跳过。没有基线时静态规则只作提示，Agent 钩子不会拦截，开场提示会说明这一点 |
| `--advanced` | 展开项目工作流、Agent 检查和安装范围。默认向导最多两页 |
| `--no-gitignore` | 跳过通用忽略规则。默认在首次接入或仓库还没有 `.gitignore` 时导入 |
| `--yes` | 跳过交互，使用新配置的推荐值或现有配置值 |
| `--probe-timeout SECONDS` | 每条候选命令首次试跑的等待时限，默认 180 秒 |
| `--no-commands` | 跳过探测和执行仓库的 `[[command]]` 命令 |
| `--profile minimal\|balanced\|strict` | 选规则的严格程度，见 [快速开始](../getting-started.md) |
| `--agents claude,codex` | 覆盖本次 Agent 钩子和 Skill 的安装范围。省略时先用已保存的选择，再看仓库里的 `.claude`、`CLAUDE.md`、`.codex`、`.agents`、`AGENTS.md`。仓库里没有这些文件时，只为 PATH 上找得到的 `claude`、`codex` 安装；两个都找不到就不装 Agent 钩子和 Skill |
| `--install-spec 来源` | 覆盖 CI 的 `pip install` 来源，默认固定为本机 `vibe-engine` 版本 |
| `--force` | 覆盖已有的 CI 工作流 |
| `--with-mypy` | 显式接入 Mypy，记录现有类型违规。已有 `uv.lock` 且项目环境找不到 Mypy 时，使用 `uv add --dev mypy` |
| `--package 名称` | 指定安装 Mypy 的 uv 工作区成员 |
| `--dry-run` | 预览默认或已保存的选择，不安装、不试跑。可与 `--with-mypy` 一起预览 Mypy 变更 |

「通用约束」包含提交标题、注释、Docstring、循环导入和 Markdown 链接检查。Python、Shell 和 JS/TS 页按项目内容显示，测试命令和测试完整性规则可分别勾选。「项目工作流」设置 Git 交付和开发计划。「Agent 检查」设置编辑后检查、收工前自动修复和回执。「安装范围」选择项目级 Agent 接入和 GitHub Actions 模板。

↑/↓ 移动，空格选择，Enter 下一页或确认，Esc 返回，Ctrl+C 取消。已有配置会回显，工作流和安装范围的变更会在写入前预览。交互模式会列出即将执行的仓库命令并请求确认，已验证通过的候选才会写入 `[[command]]`。

`init` 会创建或更新：

| 产物 | 作用 |
| --- | --- |
| `engine.toml` | 本仓的规则配置，重跑时只写入本次选择和新接入的命令 |
| `.claude/settings.json` 的 Stop、UserPromptSubmit、SessionStart、PostToolUse 钩子 | Claude Code：会话开始时输出本仓的规则摘要；每轮开始时记下当时的改动；改完一个文件立刻检查它；收工前跑检查，未通过就拦住并把报告交给 agent |
| `.codex/hooks.json` | 同上，给 Codex，但没有“改完文件就检查”（Codex 的文档没写编辑后钩子的文件路径字段） |
| `.engine/.gitignore` | 将报告 `report.html`、事件日志 `events.jsonl` 及其锁文件和验证记录目录 `evidence/` 和本地安装记录 `init-state.json` 排除出 Git |
| `.githooks/pre-commit` 和 `core.hooksPath` | git 提交前跑检查 |
| `.github/workflows/vibe-engine.yml` | 自动生成。已有文件时保留，`--force` 才覆盖 |
| `.claude/skills/` 和 `.agents/skills/` 下的 `correction-to-rule`、`verify-feature`、`package-manager-migration` | 引导 agent 把纠正写成规则、为功能补验证、迁移包管理器，每次 `init` 都会更新 |
| `docs/feature-map.md` | 功能地图模板（每个功能一节，写验证命令），已存在则保留 |

`init` 不会修改 AGENTS.md。没有钩子的场景由提交关卡和 CI 兜底。

终端输出中，同一个钩子文件只占一行，例如 `.claude/settings.json：已加入 6 类钩子`。保留了已有命令或无法解析文件时，另起一行说明。

在还不是 Git 仓库的目录运行时，`init` 只写入 `engine.toml`、Agent 钩子和 Skill、功能地图和基线，跳过 `.githooks/`、`.gitignore` 和 CI 工作流，并在预览开头提示先运行 `git init`。环境诊断把提交关卡和 CI 标为“已跳过”。运行 `git init` 后再执行一次 `vibe-engine init`，会补上这三项，`engine.toml` 保持不变。

`engine.toml` 的注释跟随界面语言（`--ui-lang`、`VIBE_ENGINE_UI_LANG` 等），字段相同。功能地图和三个 Skill 也有中英文两份，按界面语言写入。

如果其他工作流的 `run` 步骤直接运行 `vibe-engine check --gate ci`，`init` 仍会生成工作流并指出重复检查的位置。通过脚本或可复用工作流间接调用时，需要查看现有工作流确认。

??? info "提交关卡的钩子文件怎么写，会不会覆盖你自己的"
    - 本仓已用 pre-commit 框架时，只打印要加的片段。
    - `.githooks/pre-commit` 只有在不存在、或内容和引擎生成的完全一致时才会被写入；里面有你自己加的命令就原样保留。
    - 仓库在 `.git/hooks` 里已有可执行的钩子时，不改 `core.hooksPath`（改了会停用它们），而是把提交检查装进 `.git/hooks/pre-commit`；那里已有 pre-commit 就不动，只提示手动加一行。
    - `core.hooksPath` 写在 `.git/config` 里，不随仓库同步，**每个新克隆需重新运行 `vibe-engine init`**。

运行 `vibe-engine init`，在「通用约束」页勾选「校验 Git 提交标题」即可启用检查。选项默认不勾选，确认后保存到 `engine.toml`。格式为 `type(scope): 摘要`，`(scope)` 可省略。类型可以是 `feat`、`fix`、`docs`、`refactor`、`test`、`chore`、`revert`。例如 `fix(cli): 修复空配置导致的启动失败`。Git 自动生成的标题也要符合此格式，例如回滚时可以用 `git revert -e` 将标题改为 `revert: 撤销某项改动`。

检查失败时，Git 会拒绝提交，并在错误输出中显示格式和示例。已有 `commit-msg` 会保留。使用自定义钩子目录或 pre-commit 框架时，按 `init` 输出的提示接入生成的脚本。

### ignore

`vibe-engine ignore` 从当前目录或 `--root` 指定的目录定位 Git 根，列出仍可见的未跟踪文件及建议规则。交互模式下输入 `y` 写入，非交互模式默认预览。`--apply` 直接写入根目录的 `.gitignore`。目录内已有例外时保留例外，例如依赖目录内部的 `!README.md`。详见[快速开始](../getting-started.md)。

### uninstall

```bash
vibe-engine uninstall
vibe-engine uninstall --yes
```

默认预览。加 `--yes` 后移除项目内由 `init` 加入的 Agent 钩子、Skills、Git 提交钩子和 CI 工作流。卸载会保留同一文件里的其他设置，并在安全时撤销 `init` 设置的本地 `core.hooksPath`。安装后手动修改过的独立文件会保留，并提示手动核对。

已提交到 Git 的 `.githooks/` 钩子会保留，供团队其他克隆使用。只在暂存区、还没提交过的生成文件（例如接入后 `git add -A` 又决定卸载），内容与暂存区一致时会被删除并移出暂存区，预览显示“删除并移出暂存区”，不会留下 `AD` 状态。

| 选项 | 作用 |
| --- | --- |
| `--yes` | 执行预览中列出的卸载操作 |
| `--purge` | 同时清理规则配置、基线和功能地图。有安装记录时，仅在文件内容和权限与记录一致时删除生成文件或还原写入前的版本。接入后改过的文件会保留，预览会列出原因 |

本地安装记录会随需要保留，供后续清理使用。旧版接入或新克隆若没有记录，只移除能按生成内容识别的接入项，Git 钩子路径需手动核对。没有安装记录时，`--purge` 也只清理与模板完全一致的规则配置或功能地图，保留来源无法确认的数据和基线。用户级钩子、CLI 安装、报告、验证记录以及通过 `uv` 安装的依赖仍保留。

### install-hooks

把全部钩子装到用户级配置（`~/.claude/settings.json`、`~/.codex/hooks.json`），对所有仓生效。`--dry-run` 只显示会改什么。

### doctor

检查环境，并给出能直接照做的提示：

- 引擎用的 Python 版本、各语言的文件数；
- 需要的工具（ruff、ast-grep、shellcheck，以及启用时的 Mypy）是否可用，当前 Mypy 版本是否与基线记录一致；
- Agent 钩子的配置与本机运行记录、Codex 审查状态、Git 提交钩子、CI 工作流配置和基线状态；
- “改用”里写的路径是否存在；
- 功能地图和配置是否对得上；
- skill 副本是否过期。

### commands

```bash
vibe-engine commands [--apply] [--probe-timeout SECONDS]
```

检测 pytest、`package.json` 的 `test`、`typecheck` / `type-check` / `tsc`、`lint:check` / `lint`（ESLint）脚本，以及仓内已有的 ESLint 配置与依赖。`commands` 即使不带 `--apply` 也会以当前用户权限实际运行尚未接入的候选命令，请只在信任的仓库中使用。`--apply` 会把验证通过的命令写进 `engine.toml`。已接入的候选项只显示现有配置，由 `check` 按关卡运行。发现 Mypy 配置时，提示启用原生 `[mypy]` 并用 `vibe-engine baseline --rule mypy:` 记录存量。

已知套件耗时较长时，可运行 `vibe-engine commands --apply --probe-timeout 600`，给每条候选命令最多 600 秒。超时或失败的命令会显示原因，成功后才登记。写入配置的日常运行时限按实测耗时计算。

## Git 工作流

在仓库根目录的 [`engine.toml`](engine-toml.md#git_workflow) 选 `local` 或 `pr`，再运行 `vibe-engine init` 安装当前克隆的钩子。默认 `off`。

```bash
vibe-engine git start feat/example
```

`git start` 刷新远程基准，安全同步本地基准，按基准提交中已保存的策略创建特性分支和专用 worktree，并准备依赖。如果同步后的策略关闭了工作流或更换了远程或基准名称，命令会停止并提示核对配置。`pr` 从远程基准开工。`local` 从本地基准开工，因此上一项未推送的本地交付也会包含在新任务里。按输出的 `cd` 命令进入目录。`--path PATH` 可指定新目录。准备失败后，用同一分支名重试即可复用已登记的目录。

| 命令 | 行为 |
|---|---|
| `vibe-engine git sync` | 刷新远程基准，安全快进落后的本地基准，并检查已登记任务能否回收。`local` 会保留领先的本地基准；基准分叉时停止。 |
| `vibe-engine git finish [分支]` | 整合基准，在完整的候选检出中准备依赖并执行基线守卫和检查。默认运行 `ci` 关卡。启用 `git_workflow.changed_checks` 后，按候选相对基准的改动选择 `commit` 命令。从主目录交付时传入已登记的分支名。`local` 验证通过才快进本地基准，`pr` 验证通过后才可发布待交付内容。 |
| `vibe-engine git finish [分支] --push` | `local` 推送已验证的提交。`pr` 使用已登录的 `gh` 推送功能分支并创建或复用同仓库 PR。 |
| `vibe-engine git cleanup 分支` | 从其他目录重试回收已交付的受管任务。工作树含改动、存在未知忽略文件或分支已有新提交时会保留。 |

PR 在远端合并后，下次执行 `git start` 或 `git sync` 才会同步并检查回收条件。即使 PR 使用 squash 合并，也会核对平台记录的分支提交。需要保留或正在使用的工作树不会阻止其他安全回收。引擎在受管工作树写入的验证回执可一同回收，内容被修改的回执会保留。若已经用原生 Git 移除任务的工作树和本地分支，运行 `git cleanup 分支` 清除剩余登记，然后可以复用该任务名。

在 Claude Code 或 Codex 的环境中，`git start`、`git finish` 和 `deps prepare` 默认只汇报依赖准备结果，失败时附日志尾部。用 `--verbose` 恢复实时安装日志和详细检查输出。

### 依赖准备与迁移

新 Python 项目建议用 uv 创建并提交 `uv.lock`，新 JavaScript 项目建议用 pnpm 创建并提交 `pnpm-lock.yaml`。接入时会识别这些锁文件。`vibe-engine deps prepare` 按依赖根准备当前 worktree。不同 worktree 各自使用 `.venv` 或 `node_modules`，包管理器缓存可共享。现有 pip 和 npm 项目可以继续使用原工具。受管工作树的 `.venv/`、`node_modules/` 等依赖目录应被 Git 忽略；否则先更新并提交 `.gitignore`，再准备依赖或交付。没有 Git 的项目也可以运行 `deps prepare`，引擎将安装快照保存在 `.engine/vibe-engine-deps.json`，供下次安全重试。

用 Agent 评估、实施或复核 pip → uv 或 npm → pnpm 时，可以调用 `/package-manager-migration`。这个 skill 会盘点 CI、容器、脚本和 worktree 的安装入口，并用干净环境验收。日常按锁文件准备环境仍用 `vibe-engine deps prepare`。

```bash
vibe-engine deps migrate --root frontend --to pnpm
```

默认预览变更文件、待审查的脚本入口和源文件指纹。确认后给同一命令加 `--apply --expect 指纹`；Python 项目选 `--to uv`。生成 `[project]` 时，先在 `.python-version` 指定目标版本，例如 `3.10`。已有 `[project]` 的项目可以通过 `requires-python` 声明支持范围。可以重复传 `--verify '命令'` 加入项目自己的验收。工具在副本中生成锁文件并验证，再核对源文件是否变化，成功后才写回。

npm 迁移可更新使用兼容的官方 Node 镜像的单阶段 Dockerfile。在镜像内安装与 `package.json` 一致的 pnpm 版本，并确认迁移后的安装步骤能够从当前 `WORKDIR` 读取清单和锁文件。构建上下文须为选定的依赖根。多阶段、自定义基础镜像或 pnpm 工作区的 Dockerfile 需要先手动调整，迁移会指出文件和行号。要把镜像构建也作为应用条件，可以传入 `--verify 'docker build .'`。

已有仓库升级时，依赖旧版 `git start` 会切换当前分支的脚本需要调整。可以约定 `--path` 并让后续开发命令在该目录运行，从主目录用 `git finish 分支` 交付。升级前已创建的特性分支或手工创建的 worktree 可以在原目录运行 `git finish`，由创建者自行决定何时删除。

受管任务会在交付前核对开工时登记的模式、远程和基准分支。如果有意更改目标，请从任务目录核对 `engine.toml`，再用 `git finish --retarget` 更新尚无交付记录的任务。PR 推送前会核对同仓库、同 head 的开放 PR；已有 PR 指向其他基准时会停止。推送要求远程只有一个推送地址，local 还要求获取与推送使用相同地址。

`finish` 整合基准遇到冲突时，会列出任务目录和冲突文件。写入前钩子允许编辑这次整合中尚未解决的文件。处理后暂存文件，运行 `git commit --no-edit`，再重试 `finish`。也可以用 `git merge --abort` 中止本次整合。

推送被拒后，本地提交保留。处理远程拒绝原因后可重试。如果远程与本地已经分叉，先保留两边的提交并集成远程变更，再继续交付。

Claude Code 的 `Edit`、`Write`、`MultiEdit` 和 `NotebookEdit` 在启用钩子后会在写入前检查当前功能分支。现有的 Skill 处理器可以共存。Codex、外部终端和其他未接入的写入入口依靠推送检查。`doctor` 可查看本机的接入情况。GitHub 的分支保护仍由仓库远程设置决定。

## 检查

### check

```bash
vibe-engine check [--gate hook|commit|ci] [--all] [--no-limit] [--format json] [--verbose]
```

| 选项 | 作用 |
| --- | --- |
| （无） | 运行静态检查和所有已配置的 `[[command]]`，包括只配置给某一关卡的命令。新增违规、失败的命令或检查器错误会导致检查失败 |
| `--gate hook\|commit\|ci` | 按关卡运行，见[三道关卡](../concepts/gates.md)。`commit` 和 `ci` 均只读检查基线。基线有多余条目时，先运行 `vibe-engine check` 收紧，再暂存基线更新 |
| `--all` | 连基线内的存量一起列出，清理旧代码时用；不设 60 条上限 |
| `--no-limit` | 取消 60 条上限，但仍只列新增违规，不含基线存量 |
| `--verbose` | 恢复逐条命令与违规详情。Claude Code 和 Codex 环境默认合并通过的命令并按规则汇总违规；不影响检查结果或 JSON 输出 |
| `--format json` | 把完整结果输出成 JSON：每条违规的状态、语言、代码上下文，每条规则的原因和官方说明，可自动修复的标记；`--context N` 控制附几行代码，`--trend` 附基线历史 |

??? info "`--gate commit` 的快照模式"
    `commit` 在工作区和暂存区不一样、或有未跟踪的文件时，把暂存区导出到临时目录，静态检查和 `[[command]]` 都在那份内容上运行。工作区和暂存区完全一样时就地检查。部分暂存时，JSON 报告的当前基线取自快照，历史基线来自真实仓库。快照缺基线且使用本地基线时，文本和 JSON 的 notices 都会提示 CI 可能不同。

    - `.venv`、`node_modules` 这类被忽略的目录用符号链接接进去，命令找得到工具。
    - 命令运行时去掉 git 传给钩子的仓库绑定变量（`GIT_INDEX_FILE` 等，否则 `git commit -a` 时命令里的 `git add` 会写进提交用的临时索引）。
    - 快照里没有 `.git`，也不会让 git 往上找到别的仓库（设了 `GIT_CEILING_DIRECTORIES`），所以命令里的 git 会明确失败，而不是读到别的仓库。
    - `PYTHONPATH` 指向快照里的源码目录，可编辑安装的包导入的是暂存的版本。
    - 工作区的 `engine.toml` 解析失败或只在工作区删除，但暂存区里有有效配置时，照常检查。`git add -N` 标记为意向添加的文件尚未进入候选，不参与检查。
    - 提交和交付检查按 Git 记录的子模块提交读取文件，不使用开发目录里其他版本的子模块。缺少本地对象时会列出路径和提交 SHA，并提示手动获取；检查不会自动获取子模块。

### graph

```bash
vibe-engine graph --depth 2 --focus app.orders
```

将仓内 Python 和 JS/TS 的导入图输出为 Mermaid 源码。`--depth` 控制目录聚合层数，默认按包聚合。`--focus` 接受模块名或仓内路径，保留指定范围及直接上下游。边的标签区分循环、边界违规和仅类型导入。超过 80 个节点时需要缩小范围。

### fix

`fix --dry-run` 按实际范围显示执行目录和分批命令，包括 Ruff 解释器、安全参数和 ShellCheck 补丁应用方式。

`fix --path` 和 `verify --needed --path` 接受仓内绝对路径。以 `./` 或 `../` 开头的路径从调用目录计算，其余相对路径从项目根计算。若两个目录下有同名文件，请用 `./a.py` 或绝对路径消除歧义。路径不得越出项目。空白路径和空白规则前缀都会终止整次操作。规则的 `--path` 仍表示项目内的规则范围，`git start --path` 指定新工作树位置。

```bash
vibe-engine fix [--rule 规则] [--path 路径] [--dry-run]
```

自动修复可以安全修复的违规（Python 的 Ruff、Shell 的 ShellCheck、Markdown 的 `docs:absolute-link`），改完立即重新检查。JS / TS 不提供自动修复。

- 调用 ruff 时一律加 `--no-unsafe-fixes`，目标仓开了 `unsafe-fixes` 也不会执行不安全的修复。
- `--rule`、`--path` 限定范围；shellcheck 也只修选中的规则，并遵守配置的最低严重度。
- `--dry-run` 只显示会运行什么。初次检查有工具错误时，试运行和正式修复都会报告错误、返回非零，并且不改文件。

## 基线

| 命令 | 作用 |
| --- | --- |
| `vibe-engine baseline` | 首次接入时把存量违规记入 `.engine/baseline.json`；已有基线时拒绝重建 |
| `vibe-engine baseline --rule 前缀` | 只为新加的规则记录存量 |
| `vibe-engine baseline --reset` | 整体重建，CI 的 `guard` 会拦住没有理由的增长 |
| `vibe-engine guard --base origin/main` | CI 用：检查基线增长、未记录的放宽以及冻结路径改动 |

`--rule` 可以重复指定，但不能与 `--reset` 同用。原理见[基线只减不增](../concepts/baseline.md)。

## 规则

| 命令 | 作用 |
| --- | --- |
| `vibe-engine rule ban API --why … --instead …` | 禁用一个 API 或模块，可用 `--path`、`--except` 限定范围；`--bad`、`--good` 写示例，`--shared 文件` 写进共享规则文件 |
| `vibe-engine rule boundary 模块 --forbid 模块 --why … --instead …` | 禁止一个模块依赖另一些模块 |
| `vibe-engine rule guide 规则 --instead …` | 给已有规则（如 `ruff:BLE001`、`shellcheck:SC2086`）的报错补上本仓的正确做法 |
| `vibe-engine rules` | 列出本仓的规则：由谁强制、为什么、改用什么、存量、被拦次数、有没有示例、来自本仓还是共享；`--format md\|json` |
| `vibe-engine rules verify` | 用每条规则的 `bad`、`good` 示例检查它还能不能命中，CI 和提交关卡也会运行 |

`rule ban` 的规则类型任选一种：

| 类型 | 参数 |
| --- | --- |
| Python API | 位置参数 `API`，默认 `--lang python` |
| Shell 命令 | `--lang shell --command 命令名` |
| JS/TS 模块 | `--lang js --import 模块`，可重复使用 `--names 导出名` 限定具名导入 |
| JS/TS 直接调用 | `--lang js --call 函数名` |
| 语法模式 | `--lang python\|shell\|js --pattern 模式 --name 规则名` |

不同语言的写法见 [规则体系](../concepts/rules.md) 和 [三语言实现总矩阵](language-matrix.md)。

## 验证

| 命令 | 作用 |
| --- | --- |
| `vibe-engine verify --needed` | 查询当前 Git 改动关联且缺少有效记录的验证命令，不执行命令；非 Git 仓库查询全部。可重复用 `--path 文件` 代替 Git 改动列表；`--verbose` 也显示有效记录。不能与命令名或 `--add` 同用 |
| `vibe-engine verify 名字` | 运行一条 `[[command]]`，通过就写下针对当前文件内容的验证记录 |
| `vibe-engine verify 名字 --add --run … --files … --feature …` | 先运行命令，通过后写入 `engine.toml`。`--files` 可重复。如果覆盖范围包含配置文件，还会针对更新后的配置再验证一次 |

在 Claude Code 或 Codex 环境中，`verify 名字` 成功时只汇报结果，失败时保留最后 20 行日志。用 `--verbose` 恢复通常的 40 行日志尾部。详见[功能验证](../guides/verification.md)。

## 观察

| 命令 | 作用 |
| --- | --- |
| `vibe-engine report` | 生成离线只读网页 `.engine/report.html`，包含总览、违规问题、功能验证、环境诊断和拦截统计。以 CI 规则扫描工作区，不运行配置的命令。见 [问题浏览器、统计与依赖图](../guides/report-and-graph.md) |
| `vibe-engine stats` | 查看收工拦截与修复、编辑拦截率、去重次数和输出字符数；Token 按 2.5 字符/Token 估算，只统计已记录的输出。`--activity`（同 `--by-agent`）展开字符数覆盖率、拦截最多的编辑规则和各运行环境活动。`--attention` 列出反复触犯的规则，`--trial` 对照试用标准，`--json` 输出 JSON |
| `vibe-engine feedback 规则 --false-positive --note …` | 记下“这次拦错了”，`stats --trial` 据此算误拦比例 |

## 供 agent 调用

`vibe-engine hook stop`、`hook prompt`、`hook session`、`hook edit`、`hook prepare`、`hook skill` 由钩子配置调用。`hook skill` 接收技能调用或斜杠命令展开事件，用于统计。这些命令一般由 agent 自动运行。行为见[接入 Claude Code 和 Codex](../guides/agents.md)。


## 命令与选项速查

所有命令均可使用 `--help`。表中列出各层级自己的长选项，内部调用也包含在内。CI 使用 `scripts/check-cli-docs.py` 与实际参数解析器比对。

| 命令 | 选项 |
|---|---|
| `vibe-engine baseline` | `--reset` `--root` `--rule` `--ui-lang` |
| `vibe-engine check` | `--all` `--context` `--format` `--gate` `--no-limit` `--root` `--trend` `--ui-lang` `--verbose` |
| `vibe-engine commands` | `--apply` `--probe-timeout` `--root` `--ui-lang` |
| `vibe-engine deps migrate` | `--apply` `--expect` `--root` `--to` `--ui-lang` `--verify` |
| `vibe-engine deps prepare` | `--root` `--ui-lang` `--verbose` |
| `vibe-engine deps` | `--ui-lang` |
| `vibe-engine doctor` | `--root` `--ui-lang` |
| `vibe-engine feedback` | `--false-positive` `--note` `--root` `--ui-lang` |
| `vibe-engine fix` | `--dry-run` `--path` `--root` `--rule` `--ui-lang` |
| `vibe-engine git cleanup` | `--root` `--ui-lang` |
| `vibe-engine git finish` | `--push` `--retarget` `--root` `--ui-lang` `--verbose` |
| `vibe-engine git pre-push` | `--ui-lang` |
| `vibe-engine git start` | `--path` `--root` `--ui-lang` `--verbose` |
| `vibe-engine git sync` | `--root` `--ui-lang` |
| `vibe-engine git` | `--ui-lang` |
| `vibe-engine graph` | `--depth` `--focus` `--root` `--ui-lang` |
| `vibe-engine guard` | `--base` `--root` `--ui-lang` |
| `vibe-engine hook edit` | `--ui-lang` |
| `vibe-engine hook prepare` | `--ui-lang` |
| `vibe-engine hook prompt` | `--ui-lang` |
| `vibe-engine hook session` | `--ui-lang` |
| `vibe-engine hook skill` | `--ui-lang` |
| `vibe-engine hook stop` | `--ui-lang` |
| `vibe-engine hook` | `--ui-lang` |
| `vibe-engine ignore` | `--apply` `--root` `--ui-lang` |
| `vibe-engine init` | `--advanced` `--agents` `--baseline` `--dry-run` `--force` `--install-spec` `--no-baseline` `--no-commands` `--no-gitignore` `--package` `--probe-timeout` `--profile` `--root` `--ui-lang` `--with-mypy` `--yes` |
| `vibe-engine install-hooks` | `--agents` `--dry-run` `--ui-lang` |
| `vibe-engine report` | `--output` `--root` `--ui-lang` |
| `vibe-engine rule ban` | `--bad` `--call` `--command` `--except` `--good` `--import` `--instead` `--lang` `--name` `--names` `--path` `--pattern` `--root` `--shared` `--ui-lang` `--why` |
| `vibe-engine rule boundary` | `--bad` `--forbid` `--good` `--instead` `--lang` `--root` `--shared` `--ui-lang` `--why` |
| `vibe-engine rule guide` | `--instead` `--root` `--ui-lang` |
| `vibe-engine rule` | `--ui-lang` |
| `vibe-engine rules` | `--format` `--root` `--ui-lang` |
| `vibe-engine stats` | `--activity` `--attention` `--by-agent` `--json` `--root` `--trial` `--ui-lang` |
| `vibe-engine uninstall` | `--purge` `--root` `--ui-lang` `--yes` |
| `vibe-engine verify` | `--add` `--feature` `--files` `--needed` `--path` `--root` `--run` `--ui-lang` `--verbose` |
| `vibe-engine` | `--ui-lang` `--version` |
