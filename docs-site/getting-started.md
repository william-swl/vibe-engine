# 快速开始

本机安装一次 `vibe-engine`，然后在每个目标仓库里配置本地检查。`init` 同时生成 GitHub Actions 工作流。

```mermaid
flowchart TB
    A["本机安装 vibe-engine<br/>（一次即可）"] --> B["在目标仓库运行 vibe-engine init"]
    B --> C["选择规则、接入命令、记录基线"]
    C --> D["查看环境诊断和首次检查结果"]
    D --> E["使用 GitHub Actions 时提交生成的工作流"]
```

## 第 1 步：安装 `vibe-engine`

支持 macOS 和 Linux，运行 `vibe-engine` 需要 Python 3.9 或更新版本。Windows 不受支持。

推荐用 [pipx](https://pipx.pypa.io/stable/installation/) 从 PyPI 安装 CLI。pipx 为工具创建独立环境，不会改动项目依赖，也不用先进入目标仓库。

```bash
pipx install vibe-engine
vibe-engine --help
```

如果终端找不到 `vibe-engine`，运行 `pipx ensurepath` 后重新打开终端，再试一次。以后可用 `pipx upgrade vibe-engine` 升级。如果已激活项目的虚拟环境，也可以用 `python -m pip install vibe-engine` 安装。

使用 uv 时可运行 `uv tool install vibe-engine`，使命令能在之后触发 Git 或 Agent 钩子时继续使用。

!!! tip "选择能解析项目语法的 Python 版本"
    `vibe-engine` 使用自身运行环境里的 `ast` 模块。如果项目使用了 Python 3.12 新增的语法（如 `def f[T](x: T)`），而工具运行在 Python 3.10，引擎会提示并跳过该文件的 AST 检查，Ruff 仍会运行。初次安装时，如果本机已安装 Python 3.13，可用下面的命令替代 `pipx install vibe-engine`：

    ```bash
    pipx install --python python3.13 vibe-engine
    ```

## 第 2 步：在目标仓库接入

进入项目根目录后运行：

```bash
vibe-engine init
```

首次接入时，终端最多显示两页。通用约束包括禁止就地屏蔽、循环导入和 Markdown 链接。语言页汇集仓库实际使用的 Python、Shell 和 JS/TS 规则。

`vibe-engine init --advanced` 打开完整向导，提供独立的语言页以及「项目工作流」「Agent 检查」「安装范围」。可调整文档路径、Git 交付、计划目录，以及选择要安装钩子的 Agent 和 CI 模板。

用 ↑/↓ 移动焦点，空格选择，Enter 下一页或确认，Esc 返回上一页，Ctrl+C 取消。再次运行会读取 `engine.toml` 中的现有配置，只回写变更。放宽检查时需要说明原因，修改安装范围或工作流时会先预览并确认。

`init` 接入本地关卡，试跑项目测试、类型检查和已有 ESLint，通过的命令写入 `[[command]]`，然后记录基线、诊断环境并运行一次完整检查。已有基线保留，新启用的规则只补记自己的存量。首次检查通过，且诊断确认三个关卡已接入、没有待办或警告时，终端会显示「接入完整」。首次检查失败时 `init` 返回非零退出码。

非交互环境或使用 `--yes` 时直接采用推荐值（首次接入）或现有值（重新接入）。命令探测会执行项目脚本，请只在信任的仓库中运行。`--no-commands` 跳过探测和仓库命令，`--no-baseline` 跳过接入时记录存量。

自动接入命令时，试跑超过 5 秒的命令只进入提交和 CI 关卡。自动接入的 pytest 默认按改动选测，无法确定影响范围时回退全量，CI 始终运行完整测试命令。

首次接入检测到可用的 `tsc` 和仓根 TypeScript 项目配置时，默认启用原生 `[tsc]`，类型诊断可按行记录存量。已有接入可运行 `vibe-engine init --advanced` 勾选类型检查。项目已经登记自定义类型检查命令时，向导会保留原设置。

### 检查 `.gitignore`

首次接入会加入 `.DS_Store`，并根据项目标记补充 Python 缓存、虚拟环境或 `node_modules/` 等常见规则。可用 `vibe-engine init --no-gitignore` 跳过。

在 Git 仓库任意目录运行 `vibe-engine ignore`，可查看仍出现在未跟踪文件里的缓存、依赖目录和 `.env`、`.env.local` 等文件。每条建议都附一条实际命中的路径。输入 `y` 将建议一次写入仓库根目录的 `.gitignore`。在非交互环境中，命令默认预览，可用 `vibe-engine ignore --apply` 显式导入。

英文为命令的默认语言。可加 `--ui-lang zh` 临时切换中文，或用 `git config --local vibe-engine.language zh` 保存当前仓库的语言偏好。

### 在 GitHub Actions 接入 CI

`init` 默认生成工作流，固定安装 `vibe-engine==<本机版本>`。「安装范围」页可取消勾选模板生成以沿用已有 CI。需要指定其他安装来源时可用 `--install-spec`，需要覆盖生成的工作流时加 `--force`。

生成工作流时，如果 `[mypy]` 已启用，CI 会在检查前安装 Mypy 和可识别的项目依赖。有 `uv.lock` 时按锁文件同步项目及工作区成员，环境里缺少 Mypy 时再补装。pip 项目会安装已有的 `requirements.txt`、`requirements-dev.txt` 和可安装的项目，有 `dev` extra 时一并安装。自定义依赖安装方式或 `[mypy].command` 所需的其他工具，可在检查前补充对应步骤。

把 `.github/workflows/vibe-engine.yml`、`engine.toml` 和 `.engine/baseline.json` 一并提交。如果已有工作流直接运行 `vibe-engine check --gate ci`，`init` 会指出文件位置，便于你清理重复步骤。如果项目的测试或类型检查需要额外依赖，在检查步骤前安装。默认在 PR 和推送到 `main` 时运行检查，并在 PR 中运行 `guard`。如果默认分支名不同，请更新 `push.branches`。

### `vibe-engine commands --apply` 的工作方式

!!! warning "命令探测会执行项目脚本"
    `vibe-engine commands` 即使不带 `--apply`，也会以当前用户权限运行尚未接入的候选命令。`--apply` 控制是否把验证通过的命令写入 `engine.toml`。请只在信任的仓库中运行。

1. **写入的是命令入口，而非单条测试用例**：即使项目包含数百上千条 `pytest` 用例，写入 `engine.toml` 的也只是一条命令入口：
   ```toml
   [[command]]
   name = "tests"
   run = "pytest"
   gates = ["commit", "ci"]
   timeout = 120
   ```
   引擎按进程退出码判定结果：全部通过（退出码 `0`）放行，任一条失败（非 `0`）阻断，并直接透传 `pytest` 自身的失败输出。
2. **日常关卡只执行已登记的命令**：测试通过 `[[command]]` 接入后，`check` 和钩子才会按关卡调用它。命令探测时的试跑独立于日常检查。
3. **与 Mypy 的协作**：`init` 检测到项目已有 Mypy 配置和可执行程序时，会自动启用原生 `[mypy]`（而非将其写进 `[[command]]`），使类型错误支持按行进基线、只拦新增；也可显式运行 `vibe-engine init --with-mypy`。

### 选择初始严格程度（`--profile`）

| 档位 | `comment_ban` | `no_suppression` | `docstrings` | `import_cycles` | Ruff 额外类别 | ShellCheck 最低级别 |
| --- | --- | --- | --- | --- | --- | --- |
| `minimal` | 关 | 关 | `allow` | `off` | 无 | `warning` |
| `balanced`（默认） | 关 | **开** | `allow` | `off` | 无 | `info` |
| `strict` | **开** | **开** | `public`（仅公开接口） | `on` | `SIM`、`UP` | `style` |

首次接入时，Python 预选 Ruff 的缺陷检查、异常处理和调试断点规则，检测到 pytest、Mypy 或异步函数时会预选对应选项。JS/TS 可以复用已有 ESLint 和类型检查脚本。`debugger` 与空 `catch` 由引擎检查并支持基线。想沿用项目自身的 Ruff 规则，在 `[ruff]` 里设 `select = "repo"`。

### `init` 往仓库里放了哪些文件

```text
你的仓库/
├── engine.toml                         # 统一规则配置（重复接入时按选择更新）
├── .engine/
│   ├── baseline.json                   # 存量基线（需要提交进 git）
│   ├── init-state.json                 # 本地安装记录（供卸载使用）
│   └── .gitignore                      # 忽略本地安装记录、报告、事件日志及验证记录
├── .claude/                            # 仓库里有 Claude Code 痕迹，或 PATH 上有 claude 时
│   ├── settings.json                   # Claude Code 钩子（SessionStart/Prompt/Edit/Stop）
│   └── skills/                         # correction-to-rule、verify-feature、package-manager-migration
├── .codex/hooks.json                   # Codex 钩子（同上按 codex 探测，需在 Codex 中信任后生效）
├── .agents/skills/                     # 给 Codex 的同名 skill
├── .githooks/pre-commit                # 本地提交关卡（并设置 git core.hooksPath；非 Git 目录跳过）
├── .github/workflows/vibe-engine.yml   # 自动生成，已存在时保留
└── docs/feature-map.md                 # 功能地图模板（已存在则保留）
```

!!! note "`init` 绝不修改 `AGENTS.md` 和 `CLAUDE.md`"
    `vibe-engine` 不会往你的提示词文档里塞规则。会话开始时，`SessionStart` 钩子会自动把精简规则摘要注入给 AI。如果你的仓库已有很长的 `AGENTS.md`，请看下一篇 [旧仓落地与 AGENTS.md 瘦身](onboarding-workflow.md)。

!!! warning "团队新克隆仓库要记住的一件事"
    Git 的 `core.hooksPath` 写在本地 `.git/config` 里，不会随 `git clone` 同步。新克隆已有 `engine.toml` 的项目后运行 `vibe-engine init --yes` 激活本地 Git 和 Agent 钩子并运行诊断。快速激活保留 `engine.toml` 和 `.engine/baseline.json`，也跳过命令试跑。交互运行时可接受默认选项，或输入 `n` 进入完整配置。自定义钩子目录或 pre-commit 框架需要按诊断指引接入。Agent 会话开始时会提示尚未生效的提交检查。

## 第 3 步：日常拦截输出示例

假设你在 `engine.toml` 里禁用了 `time.sleep`（示例规则），AI 在 `src/pipe/run.py` 第 6 行写了 `time.sleep(30)`。当 AI 准备收工时，收工钩子会以**退出码 2** 阻断，并向 AI 返回：

```text
src/pipe/run.py:6 [banned:time.sleep] 用 sleep 等任务状态会拖慢流程，还会掩盖竞态。 改用：调用 utils.waiting.wait_until(条件, timeout)。
    time.sleep(30)
按规则：banned:time.sleep ×1
未通过：新增违规 1 处，基线内存量 0 处，命令 0/0 通过。
```

AI 拿到这段反馈后，立刻知道**错在哪行、为什么不行、以及本仓库该改用什么**，直接修改代码后再次通过检查。

## 下一步

- 老仓库如何让强 AI 帮你挖掘规则、把冗长的 `AGENTS.md` 瘦身迁进 `engine.toml`：[旧仓落地与 AGENTS.md 瘦身](onboarding-workflow.md)
- 理解三道关卡（收工 / 提交 / CI）分别做什么：[三道关卡](concepts/gates.md)
- 确认环境已经真的生效：[如何判断工具按预期发挥作用](troubleshooting/verify-it-works.md)
