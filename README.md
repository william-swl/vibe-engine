# vibe-engine

**让 AI 写的代码，在每个仓里都过同一套确定性检查。**

每个仓只放一份 `engine.toml`。AI Agent 收工、本地 Git 提交、远端 CI 三道关卡运行同一套规则与命令。核心目标是把“纠正 AI”变成确定性门禁，而不是往 `AGENTS.md` 里继续堆自然语言提醒。

支持 **Python、Shell、JS / TS**。默认只拦“这一轮新写出来的、会出错的问题”；可安全修复的交给 `vibe-engine fix`；Python 项目可启用原生 `[mypy]`，把类型错误记入基线并拦截新增。

```text
你纠正 AI 一次 → 固化为规则（engine.toml）→ 收工 · 提交 · CI 三道关卡同一套规则
                                          → 违规被拦，报错写明 why + instead → AI 当场改对
```

## 它有什么不同

- **旧仓无痛接入**：先把存量违规按内容指纹记成基线，之后只拦新增，而且修掉存量自动收紧（只减不增）。
- **报错会教人怎么改**：每条自定义规则强制写 `why`（为什么禁）和 `instead`（改用什么），还能给 Ruff / ShellCheck / Mypy 外挂本仓改法。
- **防 AI 走捷径**：禁止 `# noqa` / `@ts-ignore` / `# pragma: no cover` 等就地屏蔽；放宽检查必须写 `[[loosened]]` 留痕，CI 的 `guard` 把关。
- **证明真的跑通了**：核心功能可用 `verify = true` 绑定文件内容哈希，改一个字节就必须重新跑通验证。

## 安装

支持 macOS 和 Linux。Windows 不受支持。引擎需要 Python 3.9 或更新版本。

从 PyPI 安装稳定版：

```bash
python -m pip install vibe-engine
```

从源码安装或参与开发：

```bash
git clone https://github.com/william-swl/vibe-engine.git
cd vibe-engine
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
ln -s "$PWD/.venv/bin/vibe-engine" ~/.local/bin/vibe-engine
```

建议用比你仓里代码更新的 Python 建这个虚拟环境，原因和做法见 [快速开始](https://github.com/william-swl/vibe-engine/blob/main/docs-site/getting-started.md)。

## 在一个仓里接入

```bash
cd 你的仓
vibe-engine init --baseline
vibe-engine commands --apply
vibe-engine doctor
vibe-engine check
```

`vibe-engine commands` 即使不带 `--apply` 也会执行探测到的脚本，请只在信任的仓库中运行。`--apply` 会把通过验证的命令写入 `engine.toml`。

使用 GitHub Actions 时，显式指定 CI 安装的版本：

```bash
vibe-engine init --install-spec 'vibe-engine==0.1.0'
```

提交生成的 `.github/workflows/vibe-engine.yml`。如果已接入测试或类型检查，在工作流的检查步骤前安装项目依赖。详见 [快速开始](https://github.com/william-swl/vibe-engine/blob/main/docs-site/getting-started.md)。

## 开发本仓

CI 使用 Python 3.9 和 3.13 运行测试，并用 3.13 运行完整门禁。建议在本地用 3.13 创建并激活虚拟环境，让测试、Mypy 和命令行工具共享同一套依赖。

```bash
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev,docs]"
python -m pytest -q
vibe-engine check --gate ci
mkdocs build --strict
```

`[dev]` 在 Python 3.10 及以上安装本仓锁定版本的 Mypy。已有多个虚拟环境时，先用 `.venv/bin/python -m mypy --version` 确认开发依赖装在 `.venv` 里，避免不知情地借用 `venv` 里的 Mypy。完整门禁会检查本仓 Markdown 的文件链接，严格构建还会检查 MkDocs 的导航和站内引用。

## 文档导航

在线阅读 [vibe-engine 文档](https://william-swl.github.io/vibe-engine/)。`main` 分支上的文档通过 MkDocs 严格构建后自动发布到 GitHub Pages。

文档源文件位于 `docs-site/`。在本地预览：

```bash
.venv/bin/pip install -e ".[docs]"
.venv/bin/mkdocs serve
```

然后打开 <http://127.0.0.1:8000>，也可以直接阅读源文件：

| 想了解 | 看这里 |
| --- | --- |
| 价值点、上下游工具关系、负责/不负责什么 | [价值点与上下游关系](https://github.com/william-swl/vibe-engine/blob/main/docs-site/overview/why-and-position.md) |
| 底层怎么实现（语言包、基线、快照、哈希） | [底层实现原理](https://github.com/william-swl/vibe-engine/blob/main/docs-site/overview/architecture.md) |
| 安装与 5 分钟快速接入 | [快速开始](https://github.com/william-swl/vibe-engine/blob/main/docs-site/getting-started.md) |
| 规则写不全怎么办、`AGENTS.md` 怎么瘦身 | [旧仓落地与 AGENTS.md 瘦身](https://github.com/william-swl/vibe-engine/blob/main/docs-site/onboarding-workflow.md) |
| 收工 / 提交 / CI 三道关卡分别做什么 | [三道关卡](https://github.com/william-swl/vibe-engine/blob/main/docs-site/concepts/gates.md) |
| 旧仓基线自动收紧与 `guard` | [存量基线](https://github.com/william-swl/vibe-engine/blob/main/docs-site/concepts/baseline.md) |
| `banned` / `boundary` / `guidance` / `command` 区别与自证 | [规则体系与报错](https://github.com/william-swl/vibe-engine/blob/main/docs-site/concepts/rules.md) |
| 屏蔽禁令、注释禁令与三语言 Docstring | [屏蔽、注释与 Docstring](https://github.com/william-swl/vibe-engine/blob/main/docs-site/concepts/comments-and-suppressions.md) |
| `vibe-engine fix` 机制与为什么 `autofix` 默认关 | [自动修复与 Linter 边界](https://github.com/william-swl/vibe-engine/blob/main/docs-site/concepts/autofix-and-linters.md) |
| 类型检查、空值防御与单元测试约束 | [类型检查与单元测试](https://github.com/william-swl/vibe-engine/blob/main/docs-site/concepts/types-and-testing.md) |
| 怎么确认工具按预期生效、意愿冲突与故障排查 | [生效验证与排查](https://github.com/william-swl/vibe-engine/blob/main/docs-site/troubleshooting/verify-it-works.md) |
| Python / Shell / JS-TS 实现细节总对照 | [三语言实现总矩阵](https://github.com/william-swl/vibe-engine/blob/main/docs-site/reference/language-matrix.md) |
| `engine.toml` 全字段与 TOML 语法说明 | [engine.toml 配置参考](https://github.com/william-swl/vibe-engine/blob/main/docs-site/reference/engine-toml.md) |
| 所有 CLI 命令一览 | [CLI 命令参考](https://github.com/william-swl/vibe-engine/blob/main/docs-site/reference/commands.md) |
| 现在做不到什么 | [已知局限](https://github.com/william-swl/vibe-engine/blob/main/docs-site/reference/limitations.md) |
