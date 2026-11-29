# 问题浏览器（`report`）、统计（`stats`）与依赖图（`graph`）

除了拦截报错，`vibe-engine` 还提供三个观察工具，帮你从全局看清仓库的技术债分布、AI 的真实改错表现，以及模块间的依赖结构。

---

## 一、问题浏览器（`vibe-engine report`）

```bash
vibe-engine report
```

默认生成一个**完全自包含、只读**的静态网页 `.engine/report.html`（已自动列入 `.engine/.gitignore`），无需起本地服务，双击就能在浏览器里打开：

```mermaid
flowchart LR
    A["总览<br/>新增/存量、语言占比、基线历史趋势"] --> B["组合筛选<br/>按规则 / 目录 / 语言 / 仅新增 / 可自动修"]
    B --> C["违规明细<br/>展开查看前后代码上下文"]
    C --> D["右侧修复指引<br/>why/instead + 精准修复命令 + 一键复制给 AI 的任务单"]
```

- **基线趋势图**：自动读取 Git 历史中 `.engine/baseline.json` 的演进（最多 200 次提交抽样），直观看到历史技术债是否在持续下降。
- **一键给 AI 派单**：右侧面板会把选中的可自动修复项组装成严格限定文件范围的 `ruff` / `shellcheck` 命令，并为每批最多 30 处存量生成可直接复制给 AI 的修复任务提示词（附带“只改所列位置、不加屏蔽、不改 `engine.toml` 和基线”的约束）。
- **接入与活动面板**：展示工具就绪度、Codex 钩子信任状态、同会话反复触发的规则、以及 Skill 调用统计。
- **为什么只读**：页面不提供改代码或改基线的按钮，确保不会绕过“基线只减不增”和 `guard`；同时以 `ci` 语义扫描，不会改动工作区基线或执行 `[[command]]`。

!!! danger "注意保护源码隐私"
    `.engine/report.html` 包含仓库的源码上下文行，请勿提交进 Git 或发给无权看代码的人。

需要接入自己的脚本或仪表盘时，用 JSON 导出完整数据：

```bash
vibe-engine check --format json --context 3 --trend
```

---

## 二、拦截统计与误报反馈（`stats` & `feedback`）

每次收工钩子运行后，引擎都会往 `.engine/events.jsonl`（不提交）追加一行脱敏统计。你可以随时查看真实效果：

```bash
vibe-engine stats                 # 汇总拦截次数、同会话内修好的比例、耗时
vibe-engine stats --attention     # 找出在多个会话里反复被拦、AI 老改不对的规则
vibe-engine stats --by-agent      # 按本地关卡、Agent 环境与 Skill 触发情况分类汇总
vibe-engine stats --trial         # 对照试用健康度标准，结合误报记录计算误拦率
```

如果你发现某条规则拦截错了，随手记一笔误报，方便后续优化规则：

```bash
vibe-engine feedback banned:time.sleep --false-positive --note "压测脚本里需要固定间隔"
```

---

## 三、架构依赖图（`vibe-engine graph`）

想在配置 `[[boundary]]` 或排查 `import_cycles` 前先看清仓库的真实模块依赖？直接用 `graph` 生成 Mermaid 图：

```bash
# 按 2 层目录聚合，聚焦 app.orders 及其直接上下游
vibe-engine graph --depth 2 --focus app.orders

# JS / TS 项目同样支持按路径聚焦
vibe-engine graph --depth 2 --focus src/pages
```

=== "Python"

    - 基于 `ast` 和 `source_roots` 解析仓内绝对导入和相对导入。
    - 边标签会显式标出 **循环依赖** 和 **越界依赖**。

=== "JS / TS"

    - 基于 `ast-grep` + `jsresolve`（相对路径、workspace 包名、`tsconfig.json` `paths`）构建依赖图。
    - 边标签区分 **循环依赖**、**越界依赖** 和 **仅类型导入（`import type`）**。

=== "Shell"

    - Shell 没有静态模块导入图，`graph` 不包含 Shell 文件。

*注：超过 80 个节点时会提示你用 `--depth` 或 `--focus` 缩小范围，保证生成的图可读。*
