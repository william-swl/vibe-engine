# 问题浏览器（`report`）、统计（`stats`）与依赖图（`graph`）

除了拦截报错，`vibe-engine` 还提供三个观察工具，帮你从全局看清仓库的技术债分布、AI 的真实改错表现，以及模块间的依赖结构。

---

## 一、问题浏览器（`vibe-engine report`）

```bash
vibe-engine report
```

默认生成一个**完全自包含、只读**的静态网页 `.engine/report.html`（已自动列入 `.engine/.gitignore`），无需起本地服务，双击就能在浏览器里打开：

| 页面 | 看什么 |
| --- | --- |
| 总览 | 当前工作区的静态扫描结果、建议先处理的规则、诊断和统计摘要。 |
| 违规问题 | 按规则、目录或明细浏览；可以按语言、仅新增和可自动修复组合筛选。展开明细查看上下文，或复制限定范围的修复命令与 AI 任务单。基线趋势最多抽样 200 次 Git 提交。 |
| 功能验证 | 查看当前文件内容对应的本机验证记录。文件改变或没有记录时，可以复制 `vibe-engine verify` 命令重新验证。 |
| 环境诊断 | `doctor` 的工具状态、三道关卡接入、基线、Agent 钩子矩阵、Codex 审查和 Skill 副本。CI 只看本地工作流，不表示已在远端执行，也不代表启用了分支保护。 |
| 拦截统计 | 本机收工检查、拦截和同会话改好比例、每日结果与数据表、试用对照、重复触发规则，以及按关卡和执行环境分组的记录。没有记录时，不把缺少分母的比例显示为 0%。 |

拦截统计页上方的「值得看一眼的规则」会列出连拦后放行、同会话连续出现、跨会话反复触发等情况。规则的 `instead` 显示为「改用」，匹配的 `[[guidance]]` 显示为「本仓做法」。两者都存在时会同时显示。

可以用 `#doctor`、`#stats` 等链接直接打开对应页面。窄屏时导航可以横向滚动，顶栏可以切换深浅色。

页面文字、日期和数字格式跟随界面语言，例如 `vibe-engine report --ui-lang en` 生成英文页面，复制给 AI 的修复任务也是英文。规则说明、`why` 和 `instead` 按 `engine.toml` 原文显示。

报告以 CI 规则扫描当前工作区，不会修改基线，也不会运行 `[[command]]` 或规则自证。**扫描通过不等于本次提交或完整 CI 可以通过。** 拦截统计来自当前克隆本机保留的 `.engine/events.jsonl`，不汇总远端 CI 或其他克隆。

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
vibe-engine stats --attention --by-agent
vibe-engine stats --trial         # 对照试用健康度标准，结合误报记录计算误拦率
```

同时使用 `--attention` 和 `--by-agent` 时，统计会保留全局结果，并按 Agent 分别列出连拦后放行、同一会话内最长连续触发次数，以及跨会话反复被拦的规则。缺少 Agent 标识的历史记录归入 `unknown`。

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
