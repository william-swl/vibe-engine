# 价值点与上下游关系

本页说明 `vibe-engine` 解决的工程问题、在现有工具链（Ruff、Mypy、ShellCheck、ESLint、pytest、Git hooks、CI）中的位置，以及它的职责边界。

## 1. 核心价值：把“概率性的口头提醒”变成“确定性的三道门禁”

用 AI（Claude Code、Codex、Cursor 等）写代码时，团队很快会遇到三个结构性矛盾：

1. **提示词不可靠**：把“不要用 `time.sleep`”“UI 层不要直接导 DB”“不要给测试加 `skip`”全塞进 `AGENTS.md`，模型在长上下文里照样会忘，换一个会话或换一个 Agent 又会重犯。
2. **通用 Linter 不懂你的仓库**：Ruff 知道 `sys` 没用到，但它不知道你们项目约定用 `app.waiting.wait_until` 替代 `time.sleep`，也不知道 `app.ui` 禁止导入 `app.db`。
3. **AI 极其擅长“走捷径过检查”**：检查报错时，AI 很容易顺手加一行 `# noqa`、`# type: ignore`、`@ts-ignore`、`# pragma: no cover`，或者给挂掉的测试加 `@pytest.mark.skip` / `it.only`，甚至直接把配置文件里的规则删掉。

`vibe-engine` 的核心价值，就是把这三件事收口到仓库里的一份 `engine.toml`：

- **规则只写一份，三关完全一致**：AI 收工（Hook）、本地 `git commit`（Pre-commit）、远端合并（CI）跑的是同一套检查逻辑。
- **报错自带“教人怎么改”**：自定义规则强制填写 `why`（为什么禁）和 `instead`（改用什么），让 AI 看到报错就能当场改成你们仓库的正确写法。
- **旧仓无痛接入，技术债只减不增**：通过内容指纹基线隔离历史存量，只拦新增；修掉存量自动收紧，CI 的 `guard` 严禁基线无故膨胀。
- **把“防 AI 作弊”做成默认能力**：禁行内屏蔽、禁私自改松配置、禁改完代码不跑功能验证。

## 2. 在研发工具链中的上下游关系

`vibe-engine` **不是**用来替代 Ruff、Mypy、ShellCheck、pytest 或 GitHub Actions 的，而是站在它们上面的**确定性治理编排层**：

```mermaid
flowchart TB
    subgraph UP["上游：代码生产者"]
        H["人类开发者"]
        A["AI Agent<br/>Claude Code / Codex / Cursor"]
    end

    subgraph CE["vibe-engine（仓库级治理编排层）"]
        CFG["engine.toml 统一配置<br/>banned · boundary · guidance · frozen · verify"]
        BASE["存量基线 baseline.json<br/>只拦新增 · 自动收紧"]
        GUARD["防绕过与验证<br/>no_suppression · loosened · 内容哈希证据"]
    end

    subgraph ENGINES["同层：被编排的语言与测试工具"]
        PY["Python：ast/symtable + Ruff + Mypy"]
        SH["Shell：ast-grep + ShellCheck"]
        JS["JS/TS：ast-grep + tsconfig/workspace 解析"]
        CMD["动态命令：pytest / vitest / tsc / 自定义脚本"]
    end

    subgraph DOWN["下游：代码流转关卡"]
        G1["① 收工关卡<br/>Hook Stop / Edit"]
        G2["② 提交关卡<br/>Git pre-commit 快照隔离"]
        G3["③ 远端 CI<br/>全仓检查 + guard + 强制真跑 verify"]
    end

    UP --> CE
    CE <--> ENGINES
    CE --> G1 --> G2 --> G3
```

### 能力分工：通用 Linter（Ruff / ShellCheck）与 `vibe-engine`

`vibe-engine` 不替代 Ruff 或 ShellCheck，而是在复用其语言级静态分析能力之上，补齐仓库级治理与防绕过机制：

| 维度 | 通用 Linter（Ruff / ShellCheck） | `vibe-engine` 额外提供的能力 |
| --- | --- | --- |
| **规则范围** | 语言级通用语法与易错写法（如 `F401` 未使用导入、`SC2086` 未加引号） | 在复用 Ruff / ShellCheck 的基础上，增加**仓库专属禁令** `[[banned]]`、**模块架构边界** `[[boundary]]`、**循环依赖** `import_cycles`、**路径冻结** `[[frozen]]`、**文档链接** `[docs]` |
| **报错信息** | 只描述症状（如 `BLE001: Do not catch blind exception`） | 自定义规则强制写 `why` + `instead`；还能通过 `[[guidance]]` 给 Ruff / ShellCheck / Mypy 的原生错误外挂**本仓推荐改法** |
| **旧仓存量治理** | 全量扫描，老项目开启新规则立刻几百条报错 | `.engine/baseline.json` 按代码内容指纹记录存量，**只拦新增**；修掉存量自动收紧；CI `guard` 防止基线无故增长 |
| **防 AI 绕过** | 默认允许 `# noqa`、`# shellcheck disable`；不管配置文件是否被改松 | 默认禁止就地屏蔽（`no_suppression`）；监控 `engine.toml` 变更，放宽必须写 `[[loosened]]` 留痕；规则可带 `bad`/`good` 样例自证 |
| **多工具与动态验证** | 单一静态扫描 CLI | 统一编排静态检查 + Mypy 类型基线 + `[[command]]` 测试命令 + 基于文件内容哈希的 `verify = true` 功能验证 |
| **Agent 生命周期** | 需要人或脚本手动调用 | 内置 Claude Code / Codex 钩子：开工自动注入规则摘要、改完单文件即查、收工只查本轮改动并把精简报告打回给 AI |

!!! tip "关于 JS / TS 生态的特别说明"
    在 JS / TS 仓库里，`vibe-engine` **故意不接管 ESLint 或 Biome**。因为 JS 项目的 ESLint 配置高度定制且依赖复杂；`vibe-engine` 专注用轻量级 `ast-grep` 做屏蔽禁令、注释/JSDoc 规则、禁用导入/调用、跨模块边界和循环依赖，如果你要跑项目自己的 ESLint 或 `tsc`，通过 `[[command]]` 接入即可。

## 3. 职责边界：负责什么 vs 不负责什么

明确边界能避免把工具用错地方，也能帮你决定哪些问题该交给 `vibe-engine`，哪些问题该交给别处。

### `vibe-engine` 负责的事

- **确定性的静态约束**：禁用特定 API/命令/导入/语法模式、模块依赖方向、运行时循环依赖、禁止就地屏蔽、可选的注释/docstring 禁令、Markdown 仓内链接。
- **把现有工具纳入同一套门禁**：Python 的 Ruff 和 Mypy、Shell 的 ShellCheck，以及任意测试/构建命令 `[[command]]`。
- **渐进治理与防倒退**：基线只减不增、放宽必须留痕、路径冻结保护。
- **证明“改动后真的跑通了”**：通过 `verify = true` + 文件内容哈希，在收工和 CI 阶段强制核验功能验证。
- **与 AI Agent 的确定性通信**：会话启动注入精简规则摘要、收工打回结构化报告、提供固化规则和补验证的内置 Skill。

### `vibe-engine` **不负责**的事

- **不做数据流/符号执行级别的空值与类型推导**：它不会自己算“某个变量走到第 40 行时是不是 `None`”。这类问题请交给 **Mypy / Pyright**（Python）或 **TypeScript `tsc`**（JS/TS），再加上入口层的 **Pydantic / Zod** 校验。详见 [类型检查与单元测试](../concepts/types-and-testing.md)。
- **不替代代码格式化器**：不做缩进、引号、换行排版（交给 `ruff format`、`prettier`、`shfmt`）。
- **不做主观设计评审和业务逻辑判断**：命名是否优雅、抽象是否过度、业务需求理解对不对，这些无法机械判定的事仍然靠人（以及精简后的 `AGENTS.md` 业务背景说明）。
- **不自动修改你的 `AGENTS.md` / `CLAUDE.md`**：`vibe-engine init` 绝不碰你的自然语言指引文档，而是用确定性钩子在会话开始和收工时与 AI 通信。
- **不直接替你写业务单元测试**：它通过预设规则封死“跳过测试”的作弊写法，通过内置 Skill 约束 AI 写出面向外部行为的高质量测试，并在提交/CI 时真实执行你的测试套件。

## 下一步

想看这些能力在底层究竟是怎么串起来的，继续读 [底层实现原理](architecture.md)；如果想立刻动手在一个仓里试跑，直接去 [快速开始](../getting-started.md)。
