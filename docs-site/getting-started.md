# 快速开始

本机安装一次 `vibe-engine`，然后在每个目标仓库里配置本地检查。使用 GitHub Actions 的仓库还可以生成 CI 工作流。

```mermaid
flowchart TB
    A["1. 本机安装 vibe-engine<br/>（一次即可）"] --> B["2. 在目标仓库运行<br/>vibe-engine init --baseline"]
    B --> C["3. 探测并接入测试命令<br/>vibe-engine commands --apply"]
    C --> D["4. 验证环境与首次检查<br/>vibe-engine doctor && vibe-engine check"]
    D --> E["5. 在 GitHub Actions 接入 CI<br/>vibe-engine init --install-spec …"]
```

## 第 1 步：安装 `vibe-engine`

支持 macOS 和 Linux，运行 `vibe-engine` 需要 Python 3.9 或更新版本。Windows 不受支持。

```bash
git clone <本仓库的地址> vibe-engine
cd vibe-engine
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
ln -s "$PWD/.venv/bin/vibe-engine" ~/.local/bin/vibe-engine
```

确认命令可用：

```bash
vibe-engine --help
```

!!! tip "建议用比你项目代码更新的 Python 来建这个虚拟环境"
    `vibe-engine` 本身支持 Python 3.9+，但解析 Python 源码用的是它自身运行环境的 `ast` 模块。如果你的目标仓库用了 Python 3.12+ 的新语法（如 PEP 695 泛型 `def f[T](x: T)`），而 `vibe-engine` 装在 Python 3.10 里，引擎会跳过该文件的 AST 检查（只提示不失败，Ruff 照常）。用更新的 Python（如 3.13）装 `vibe-engine` 就能彻底避免这个问题。

??? example "用 pixi 在仓库外装一个独立的新版 Python（不碰系统环境）"
    ```bash
    mkdir -p ~/.local/share/vibe-engine-python && cd ~/.local/share/vibe-engine-python
    pixi init . && pixi add "python>=3.13"
    cd - && rm -rf .venv
    ~/.local/share/vibe-engine-python/.pixi/envs/default/bin/python -m venv .venv
    .venv/bin/pip install -e ".[dev]"
    ```
    虚拟环境会指向那个独立 Python，后续不要删它。

## 第 2 步：在目标仓库接入

进入你的项目根目录，依次运行：

```bash
cd /path/to/your-repo
vibe-engine init --baseline
vibe-engine commands --apply
vibe-engine doctor
vibe-engine check
```

每条命令实际做了什么：

| 命令 | 做了什么 |
| --- | --- |
| `vibe-engine init --baseline` | 生成 `engine.toml`、接入本地 Git 与 Agent 钩子和 Skills，并把存量违规记入 `.engine/baseline.json`。如果检查器出错，命令返回非零退出码，保留接入文件供修复后重试。 |
| `vibe-engine commands --apply` | 自动探测项目里的测试/类型检查命令（如 `pytest`、`package.json` 的 `test` / `typecheck`），**先在本机真实跑通（退出码 0）**，再写入 `engine.toml` 的 `[[command]]` |
| `vibe-engine doctor` | 检查 Python 版本、依赖工具（ruff / ast-grep / shellcheck / mypy）、钩子注册状态、Codex 信任状态等 |
| `vibe-engine check` | 执行一次完整检查；刚记完基线时应该直接通过 |

### 在 GitHub Actions 接入 CI

使用 PyPI 上已发布的版本生成工作流：

```bash
vibe-engine init --install-spec 'vibe-engine==0.1.0'
```

把生成的 `.github/workflows/vibe-engine.yml`、`engine.toml` 和 `.engine/baseline.json` 一并提交。如果项目的测试或类型检查需要额外依赖，在工作流的 `vibe-engine check --gate ci` 步骤之前安装这些依赖。默认工作流在 PR 和推送到 `main` 时运行检查，并在 PR 中运行 `guard`。默认分支名不同时，更新工作流里的 `push.branches`。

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
3. **与 Mypy 的协作**：`init` 检测到项目已有 Mypy 配置和可执行程序时，会自动启用原生 `[mypy]`（而非将其写进 `[[command]]`），使类型错误支持按行进基线、只拦新增；也可显式运行 `vibe-engine init --baseline --with-mypy`。

### 选择初始严格程度（`--profile`）

| 档位 | `comment_ban` | `no_suppression` | `docstrings` | `import_cycles` | Ruff 额外类别 | ShellCheck 最低级别 |
| --- | --- | --- | --- | --- | --- | --- |
| `minimal` | 关 | 关 | `allow` | `off` | 无 | `warning` |
| `balanced`（默认） | 关 | **开** | `allow` | `off` | 无 | `info` |
| `strict` | **开** | **开** | `public`（仅公开接口） | `on` | `SIM`、`UP` | `style` |

- Python 项目首次生成配置时：`strict` 会加入 `ANN001`、`ANN201`（参数和公开函数返回值注解），检测到 pytest 时还会加入整个 `PT` 类别。其他档位在接入 Mypy 时加入这两条 `ANN` 规则，检测到 pytest 时加入选定的 `PT` 规则。
- Ruff 默认仅启用 `["F", "E9", "B", "PLE"]`（真会出错的缺陷类）；想沿用项目原有 Ruff 配置，在 `[ruff]` 里写 `select = "repo"`。

### `init` 往仓库里放了哪些文件

```text
你的仓库/
├── engine.toml                         # 统一规则配置（已存在则保留，不覆盖）
├── .engine/
│   ├── baseline.json                   # 存量基线（需要提交进 git）
│   └── .gitignore                      # 自动忽略本地报告、事件日志及其锁文件、验证记录
├── .claude/
│   ├── settings.json                   # Claude Code 钩子（SessionStart/Prompt/Edit/Stop）
│   └── skills/                         # correction-to-rule、verify-feature
├── .codex/hooks.json                   # Codex 钩子（需在 Codex 中信任后生效）
├── .agents/skills/                     # 给 Codex 的同名两个 skill
├── .githooks/pre-commit                # 本地提交关卡（并设置 git core.hooksPath）
├── .github/workflows/vibe-engine.yml   # 仅在传入 --install-spec 时生成
└── docs/feature-map.md                 # 功能地图模板（已存在则保留）
```

!!! note "`init` 绝不修改 `AGENTS.md` 和 `CLAUDE.md`"
    `vibe-engine` 不会往你的提示词文档里塞规则。会话开始时，`SessionStart` 钩子会自动把精简规则摘要注入给 AI。如果你的仓库已有很长的 `AGENTS.md`，请看下一篇 [旧仓落地与 AGENTS.md 瘦身](onboarding-workflow.md)。

!!! warning "团队新克隆仓库要记住的一件事"
    Git 的 `core.hooksPath` 写在本地 `.git/config` 里，不会随 `git clone` 同步。每个新克隆仓库的成员需要运行一次 `vibe-engine init` 才能激活本地 `pre-commit` 提交关卡。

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
