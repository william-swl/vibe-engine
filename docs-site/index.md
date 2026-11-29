# vibe-engine

**让 AI 写的代码，在每个仓库里都通过同一套确定性检查。**

每个仓库只维护一份 `engine.toml`。无论是 **AI Agent 收工**、**本地 Git 提交**，还是 **远端 CI 流水线**，运行的都是同一套规则、同一条命令。核心目标很直接：**把你对 AI 的每一次口头纠正，固化成不可绕过的确定性门禁，而不是往 `AGENTS.md` 里继续堆自然语言提醒。**

```mermaid
flowchart LR
    A["你纠正<br/>AI 一次"] --> B["固化为规则<br/>engine.toml"]
    B --> C{{"收工 · 提交 · CI<br/>三道关卡同一套规则"}}
    C --> D["违规被阻断<br/>报错写明 why + instead"]
    D --> E["AI 当场<br/>按本仓做法改对"]
```

支持 **Python、Shell、JS / TS**。默认只拦截“这一轮新写出来的、会出问题的代码”；可安全修复的问题交给 `vibe-engine fix`；旧仓库先记存量基线，只减不增。

## 解决的核心问题

| 开发中反复遇到的痛点 | 传统做法的局限 | vibe-engine 的解法 | 详见 |
| --- | --- | --- | --- |
| AI 反复犯同样的错，每次都要在对话里重说 | 写进 `AGENTS.md` / `CLAUDE.md`，长了之后模型会遗忘或注意力漂移 | 写成 `engine.toml` 规则，收工、提交、CI 三关强制执行 | [定位与价值](overview/why-and-position.md) |
| 老项目一开严格检查就冒出几百条报错 | 存量噪音把 AI 淹没，根本不敢开严格规则 | 首次接入记下**存量基线**，日常只拦新增，修掉存量自动收紧 | [存量基线](concepts/baseline.md) |
| Linter 只报“哪里错了”，AI 不懂本仓该怎么改 | AI 猜着改，经常换一种错法 | 自定义规则强制写 `why`（为什么禁）和 `instead`（改用什么），还能给 Ruff / ShellCheck / Mypy 外挂本仓指引 | [规则与报错](concepts/rules.md) |
| AI 为了过检查走捷径：加 `# noqa`、`@ts-ignore`、跳过测试、甚至改松配置 | 通用 linter 默认允许行内屏蔽，也不防改配置文件 | 内置屏蔽禁令、测试完整性预设、配置放宽必须写 `[[loosened]]` 留痕、CI `guard` 把关 | [屏蔽与注释](concepts/comments-and-suppressions.md) · [放宽与冻结](guides/loosening-and-frozen.md) |
| AI 说“改好了，逻辑闭环”，实际根本没跑通 | 静态检查证明不了运行时行为 | 给核心功能配置 `verify = true`，用**文件内容哈希**绑定验证记录，改一个字节就必须重跑 | [功能验证](guides/verification.md) |

## 按你的目标选阅读入口

1. **第一次听说，想先搞懂定位与边界**：读 [价值点与上下游关系](overview/why-and-position.md) → [底层实现原理](overview/architecture.md)。
2. **想花 5 分钟在项目里跑起来**：读 [快速开始](getting-started.md) → [旧仓落地与 AGENTS.md 瘦身](onboarding-workflow.md)。
3. **想搞清 Python / Shell / JS 的具体细节**：直接看 [核心机制](concepts/gates.md) 各页的三语言标签，或查 [三语言实现总矩阵](reference/language-matrix.md)。
4. **已经接上了，想确认它真的在工作 / 遇到工具和自己意愿冲突 / 排查异常**：直接跳到 [生效验证、意愿冲突与故障排查](troubleshooting/verify-it-works.md)。
