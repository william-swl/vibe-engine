# 放宽留痕（`[[loosened]]`）与路径冻结（`[[frozen]]`）

如果只检查代码、不看管配置文件本身，AI 很快就会学会一条终极捷径：**直接把 `engine.toml` 里的规则删掉、把开关关掉、把目录放进 `exclude`，或者把核心接口文件顺手改坏。**

`vibe-engine` 用两项机制守住规则底线和核心资产：
- **`[[loosened]]`**：任何放宽检查的行为必须显式留痕说明理由，否则收工钩子和 CI `guard` 直接拦截；
- **`[[frozen]]`**：冻结不允许轻易修改的核心接口或稳定模块，改、删、移都会被拦截。

---

## 一、放宽留痕（`[[loosened]]`）

```mermaid
flowchart TB
    A["改动了 engine.toml / 共享规则 / baseline.json"] --> B["解析改动前后的语义配置<br/>（Hook 比对本轮临时快照 · CI guard 比对主分支）"]
    B --> C{"是否存在放宽？"}
    C -->|否| OK["放行"]
    C -->|是| D{"本次改动中是否新增了<br/>what 原文匹配的 [[loosened]]？"}
    D -->|是| OK
    D -->|否| X["收工钩子退出码 2 拦截<br/>CI guard 构建失败"]
```

### 放宽的判定范围

- 关闭开关（如把 `comment_ban`、`no_suppression`、`[ruff].enabled`、`[mypy].enabled`、`[shellcheck].enabled`、`[docs].enabled` 改松），调高 `[shellcheck].severity`，或从 `[shellcheck].enable`、`[ruff].select` / `extend_select` 中移除规则。
- 收窄检查范围（缩小顶层 `paths`、`[mypy].targets`、`[docs].paths`）或增加 `exclude` / `comment_exclude`。
- 删除一条 `[[banned]]`、`[[boundary]]` 或 `[[frozen]]` 规则，把规则的作用路径改窄、例外路径改多，或收窄 JS/TS `pattern` 规则的 `syntax`（例如限制为 `"typescript"`）。
- 减少 `[[command]]` 的 `gates`，关闭某条命令的 `verify = true`，或收窄它的 `files` 范围。
- 更换 `[[command]].run` 或 `[mypy].command`，或缩短 `[[command]].timeout`。
- 让 `.engine/baseline.json` 里的存量无合法理由增长。

*注：单纯调整 TOML 排版、换顺序、加空行不算放宽，因为引擎比较的是**解析后的语义配置**；给不在 `hook` 关卡里的命令加 `files` 也不算放宽。*

### 如何合法地放宽一条规则？

当你确实有正当业务理由需要放宽检查时，在 `engine.toml` 里同步追加一条 `[[loosened]]` 记录：

```toml
[[loosened]]
what = "rules.comment_ban 关闭"
why = "tests/fixtures 下需要保留带说明的样例注释，改为只对 src 生效。"
date = "2026-12-03"
```

- `what` 必须填写**拦截报告里提示的那一行原文**。
- 记录必须出现在**本次改动**中，历史上的旧 `[[loosened]]` 不能为新的放宽背书。

!!! warning "放宽判定的两个注意点"
    1. **拆分等价规则也会触发保守拦截**：引擎逐条检查“改动前的每条规则，改动后都能找到一条完全覆盖它的同名规则”。如果你把一条规则拆成两条合起来范围等价的规则，也会被报成放宽，补一条 `[[loosened]]` 说明即可。
    2. **防君子 + 留审计证据**：`[[loosened]]` 不能物理阻止 AI 自己写一条记录，但能把“偷偷改松规则”强行变成一次**显式暴露在 Git Diff 里的动作**，由人类在 Code Review 和 CI 中审查。

---

## 二、路径冻结（`[[frozen]]`）

当某个接口文件、协议定义或核心模块已经进入发布冻结期，或者下游服务强依赖现有契约时，可以在 `engine.toml` 中冻结它（对 Python、Shell、JS / TS 及任意仓内文件均有效）：

```toml
[[frozen]]
paths = ["src/app/public_api.py", "proto/**"]
why = "下游计费服务强依赖当前接口签名与字段顺序。"
instead = "在 src/app/v2/ 下新增 v2 接口模块，不要原地修改旧接口。"
until = "2027-01-31"
```

| 字段 | 说明 |
| --- | --- |
| `paths` | **必填**：仓内相对路径。普通路径匹配文件或目录下的所有文件。`*`、`**` 和 `?` 与验证命令的 `files` 使用相同的通配语义 |
| `why` | **必填**：为什么要冻结 |
| `instead` | **必填**：改用什么方式满足需求 |
| `until` | 可选：`YYYY-MM-DD`，有效至该日期在本地时区结束；过期后 `vibe-engine doctor` 会提醒清理 |

### 冻结如何生效与解除？

比较冻结范围时，普通目录可以覆盖更深的普通路径。含通配符的条目按原样比较，改写或移除时需要留下放宽记录。

- **收工关卡（`hook stop`）**：检查本轮改动，只要修改、删除、移动或新增命中 `paths` 的文件，立即退出码 2 拦截。
- **CI 关卡（`guard --base <ref>`）**：对比基准分支，即使有人在本地删掉了 `[[frozen]]` 顺手改了文件，`guard` 依然会保留基准分支上的有效冻结并拦截！
- **正确的提前解冻流程**：先提交一个单独的 PR——移除/调整 `[[frozen]]` 并附上对应的 `[[loosened]]` 记录，经人工审批合并进主分支后，再在下一个 PR 中修改原路径。
