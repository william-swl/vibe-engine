# vibe-engine

**让 AI 写的代码，在每个仓里都过同一套确定性检查。**

每个仓只放一份 `engine.toml`。AI Agent 收工、本地 Git 提交、远端 CI 三道关卡运行同一套规则与命令。核心目标是把“纠正 AI”变成确定性门禁，而不是往 `AGENTS.md` 里继续堆自然语言提醒。

支持 **Python、Shell、JS / TS**。默认只拦“这一轮新写出来的、会出错的问题”；可安全修复的交给 `vibe-engine fix`；Python 项目可启用原生 `[mypy]`，把类型错误记入基线并拦截新增。

```text
你纠正 AI 一次 → 固化为规则（engine.toml）→ 收工 · 提交 · CI 三道关卡同一套规则
                                          → 违规被拦，报错写明 why + instead → AI 当场改对
```

## 30 秒看懂

一份 `engine.toml` 里写一条规则：

```toml
paths = ["src", "tests"]

[rules]
comment_ban = true

[[banned]]
api = "time.sleep"
lang = "python"
why = "阻塞事件循环"
instead = "用 asyncio.sleep 或注入时钟"
```

`vibe-engine check` 只拦这一轮新增的违规，报错自带 why + instead：

```text
src/app.py:5 [banned:time.sleep] 阻塞事件循环 改用：用 asyncio.sleep 或注入时钟
    time.sleep(1)
按规则：banned:time.sleep ×1
```

## 它有什么不同

- **旧仓无痛接入**：先把存量违规按内容指纹记成基线，之后只拦新增，而且修掉存量自动收紧（只减不增）。
- **报错会教人怎么改**：每条自定义规则强制写 `why`（为什么禁）和 `instead`（改用什么），还能给 Ruff / ShellCheck / Mypy 外挂本仓改法。
- **防 AI 走捷径**：禁止 `# noqa` / `@ts-ignore` / `# pragma: no cover` 等就地屏蔽；放宽检查必须写 `[[loosened]]` 留痕，CI 的 `guard` 把关。
- **证明真的跑通了**：核心功能可用 `verify = true` 绑定文件内容哈希，改一个字节就必须重新跑通验证。

## 安装

支持 macOS 和 Linux。Windows 原生不受支持；WSL2 走 Linux 路径。引擎需要 Python 3.9 或更新版本。

推荐用 [pipx](https://pipx.pypa.io/stable/installation/) 从 PyPI 安装 CLI。pipx 会隔离工具的依赖，不会改动你的项目环境：

```bash
pipx install vibe-engine
```

如果终端找不到 `vibe-engine`，运行 `pipx ensurepath` 后重新打开终端，再用 `vibe-engine --help` 确认安装成功。

也可以用 `uv tool install vibe-engine` 持久安装 CLI，供 Git 和 Agent 钩子调用。

如果已激活项目的虚拟环境，也可以运行 `python -m pip install vibe-engine`。要为 pipx 指定 Python 版本，见 [快速开始](https://william-swl.github.io/vibe-engine/getting-started/)。

当前版本 0.5.0 的 [Git 工作流](https://william-swl.github.io/vibe-engine/reference/commands/#git-工作流) 和 [接入选项](https://william-swl.github.io/vibe-engine/reference/commands/#init) 见命令参考。

已经在使用 0.2？见 [0.3 升级说明](https://william-swl.github.io/vibe-engine/releases/0.3/)，了解如何同步本地与 CI 版本，以及哪些配置变更现在需要留痕。

## 在一个仓里接入

```bash
cd 你的仓
vibe-engine init --dry-run --ui-lang zh
vibe-engine init --ui-lang zh
```

用 `--dry-run` 在写入前预览项目、模式、目标文件和命令。界面默认英文，用 `git config --local vibe-engine.language zh` 保存本仓中文偏好。

首次接入时，向导默认最多两页，展示通用约束和项目采用的语言规则。`vibe-engine init --advanced` 打开完整向导，可配置 Git 交付、Agent 检查和 CI 安装范围。用 ↑/↓ 移动、空格勾选、Enter 下一页或确认、Esc 返回上一页、Ctrl+C 取消。

克隆已有 `engine.toml` 的项目后，运行 `vibe-engine init --yes` 激活本地 Git 和 Agent 钩子并诊断环境。项目配置和基线保持原样，也跳过仓库命令试跑。

`init` 会接入通过试跑的测试、类型检查和 ESLint 命令，记录存量基线，并运行诊断和首次检查。只在信任的仓库中执行，或传 `--no-commands` 跳过仓库脚本。

`init` 自动生成 `.github/workflows/vibe-engine.yml`，从 PyPI 安装和本机相同的 `vibe-engine` 版本。使用 GitHub Actions 时提交这个文件。如果已接入测试或类型检查，在工作流的检查步骤前安装项目依赖。详见 [快速开始](https://william-swl.github.io/vibe-engine/getting-started/)。

退出项目接入时，先运行 `vibe-engine uninstall` 预览，再用 `vibe-engine uninstall --yes` 执行。规则、基线和功能地图默认保留。详见 [卸载命令](https://william-swl.github.io/vibe-engine/reference/commands/#uninstall)。

## 文档导航

在线阅读 [vibe-engine 文档](https://william-swl.github.io/vibe-engine/)，或从下面的主题开始：

| 想了解 | 看这里 |
| --- | --- |
| 价值点、上下游工具关系、负责/不负责什么 | [价值点与上下游关系](https://william-swl.github.io/vibe-engine/overview/why-and-position/) |
| 底层怎么实现（语言包、基线、快照、哈希） | [底层实现原理](https://william-swl.github.io/vibe-engine/overview/architecture/) |
| 安装与 5 分钟快速接入 | [快速开始](https://william-swl.github.io/vibe-engine/getting-started/) |
| 规则写不全怎么办、`AGENTS.md` 怎么瘦身 | [旧仓落地与 AGENTS.md 瘦身](https://william-swl.github.io/vibe-engine/onboarding-workflow/) |
| 收工 / 提交 / CI 三道关卡分别做什么 | [三道关卡](https://william-swl.github.io/vibe-engine/concepts/gates/) |
| 旧仓基线自动收紧与 `guard` | [存量基线](https://william-swl.github.io/vibe-engine/concepts/baseline/) |
| `banned` / `boundary` / `guidance` / `command` 区别与自证 | [规则体系与报错](https://william-swl.github.io/vibe-engine/concepts/rules/) |
| 屏蔽禁令、注释禁令与三语言 Docstring | [屏蔽、注释与 Docstring](https://william-swl.github.io/vibe-engine/concepts/comments-and-suppressions/) |
| `vibe-engine fix` 机制与为什么 `autofix` 默认关 | [自动修复与 Linter 边界](https://william-swl.github.io/vibe-engine/concepts/autofix-and-linters/) |
| 类型检查、空值防御与单元测试约束 | [类型检查与单元测试](https://william-swl.github.io/vibe-engine/concepts/types-and-testing/) |
| 怎么确认工具按预期生效、意愿冲突与故障排查 | [生效验证与排查](https://william-swl.github.io/vibe-engine/troubleshooting/verify-it-works/) |
| Python / Shell / JS-TS 实现细节总对照 | [三语言实现总矩阵](https://william-swl.github.io/vibe-engine/reference/language-matrix/) |
| `engine.toml` 全字段与 TOML 语法说明 | [engine.toml 配置参考](https://william-swl.github.io/vibe-engine/reference/engine-toml/) |
| 所有 CLI 命令一览 | [CLI 命令参考](https://william-swl.github.io/vibe-engine/reference/commands/) |
| 现在做不到什么 | [已知局限](https://william-swl.github.io/vibe-engine/reference/limitations/) |
