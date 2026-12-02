# 接入 Claude Code 和 Codex

`vibe-engine` 为 Claude Code 和 Codex 提供了完整的生命周期钩子（Hooks）：**开工注入规则摘要 → 改完单文件即查（Claude Code） → 收工只查本轮改动并把精简报告打回给 AI。**

没有安装钩子的场景（如 Cursor、其他 IDE 或纯手工开发）仍由本地提交关卡和远端 CI 兜底。

## 一、Claude Code 与 Codex 的差异

| 维度 | Claude Code（CLI & 桌面应用 Code 标签页） | Codex（CLI & 桌面应用） |
| --- | --- | --- |
| **项目级钩子配置** | `.claude/settings.json` | `.codex/hooks.json`（仅在受信任项目中读取） |
| **用户级钩子配置** | `~/.claude/settings.json` | `~/.codex/hooks.json` |
| **内置 Skill 位置** | `.claude/skills/` | `.agents/skills/` |
| **需要手动信任钩子吗** | 不需要 | **需要**：CLI 中运行 `/hooks`，或在桌面应用「设置 > 钩子」中审查并信任；钩子定义变动后需重新信任 |
| **改完单个文件立刻检查** | **支持**（`PostToolUse` → `hook edit`） | 不支持（Codex 钩子协议未提供编辑后文件路径字段） |

!!! warning "Codex 接入后最常见的“没生效”原因"
    `vibe-engine init` 写完 `.codex/hooks.json` 后，请在 Codex 里信任项目并审查各个钩子。`vibe-engine doctor` 会分别显示项目信任和逐个钩子的审查状态。检查项目信任时，它从仓库根目录向上查找，以最近的有效配置为准。仓库或较近的父目录明确标记为不受信任时，这项设置优先于更高层目录的信任记录。

## 二、项目级安装 vs 用户级安装

| 对比项 | 项目级（`vibe-engine init`） | 用户级（`vibe-engine install-hooks`） |
| --- | --- | --- |
| **生效范围** | 仅当前仓库，随仓库提交，团队共享 | 本机所有仓库 |
| **命令路径** | 裸命令 `vibe-engine hook …` | **绝对路径**（适合桌面 GUI 应用 `PATH` 里没有 `~/.local/bin` 的场景） |
| **没有 `engine.toml` 的仓库** | 不适用 | 钩子什么都不做，零开销直接放行 |

项目级和用户级同时安装会导致钩子各跑一次，保留一种即可（`vibe-engine doctor` 会检测并提醒）。可先用 `vibe-engine install-hooks --dry-run` 预览将要修改的文件。

## 三、一轮对话里的完整钩子生命周期与快照位置

```mermaid
sequenceDiagram
    participant S as Agent 会话
    participant H as vibe-engine hook
    participant TMP as 系统临时目录快照

    S->>H: 1. SessionStart（hook session）
    H-->>S: 注入精简规则摘要（≤ 2,000 字符，高频被拦规则置顶）

    loop 每一轮用户指令
        S->>H: 2. UserPromptSubmit（hook prompt）
        H->>TMP: 写入本轮起点快照：未提交文件哈希 + HEAD + engine.toml + baseline.json
        S->>S: AI 编辑代码文件
        opt 仅 Claude Code（[hook] on_edit 为 hard 或 all）
            S->>H: 3. PostToolUse（hook edit）
            H-->>S: 检查刚改的文件；发现尚未提示的违规时返回简报和退出码 2
        end
        S->>H: 4. Stop（hook stop）
        H->>TMP: 读取本轮起点快照，计算“本轮变动文件”与“配置/基线是否放宽”
        alt 有新增违规 / 未记录放宽 / 冻结改动 / 缺验证记录
            H-->>S: 退出码 2 + 精简报告（≤ 2,200 字符），AI 继续在当前轮修改
        else 全部通过
            H-->>S: 放行，按 [hook] receipt 输出一行回执
        end
    end
```

### Claude Code 编辑后检查

`[hook] on_edit` 默认是 `"hard"`，即时拦截禁用规则（`banned:*`）、架构边界（`boundary:*`）、屏蔽检查（`engine:no-suppression`）、冻结路径（`frozen:*`）和 Python 语法错误（`ruff:E9*`）。未用导入、未定义名称、复杂度和注释等其他违规由 `Stop` 检查。`"all"` 在编辑后运行全部适用的单文件静态检查，`"off"` 关闭编辑后检查。收工、提交和 CI 各按自己的关卡配置执行。

编辑拦截的简报最多 600 字符，每条规则最多列 3 处位置。同一轮指令里，同一文件上的同一条违规规则只提示一次。检查发现该违规已修复后，再次引入时会重新拦截。发出新一轮指令会重置提示记录。

### 开工与收工比对快照的存储位置与触发关卡

- **存放位置**：操作系统的**系统临时目录**（Python `tempfile` 目录）中，文件名按 `仓库绝对路径哈希 + session_id` 隔离。缺少 `session_id` 时没有会话快照，普通检查按全仓执行。
- **何时写入**：用户在对话中发出一轮新指令时，`UserPromptSubmit` 触发 `vibe-engine hook prompt`，记录当前未提交文件的内容哈希、`HEAD`，以及完整的 `engine.toml`（含仓内 `extends` 文件）和 `.engine/baseline.json`。
- **何时对比**：
  - **收工关卡（`hook stop`）**：读取临时快照对比本轮变动，拦新增违规、未记录放宽、基线膨胀与缺失的功能验证。
  - **提交关卡（`commit`）**：不读取本地会话快照，只查暂存区代码、测试和 `rules verify`。
  - **CI 关卡（`guard`）**：没有会话快照，直接通过 `vibe-engine guard --base origin/main` 对比 Git 主分支历史。

## 四、收工钩子的克制决策流

为了不干扰正常开发、避免陷入死循环，收工钩子的默认行为非常克制：

```mermaid
flowchart TD
    A["Stop 钩子触发"] --> B{"可定位已接入的仓库？"}
    B -->|否| P0["放行"]
    B -->|是| C{"已知配置或基线丢失<br/>或无法解析？"}
    C -->|是| G{"同一会话已连续拦截 3 次？"}
    C -->|否| D{"冻结改动 / 命令失败 / 未记录放宽 / 缺验证记录？"}
    D -->|是| G
    D -->|否| E{"有基线且存在新增静态违规？"}
    E -->|是| G
    E -->|否| P1["放行，按需输出提示或回执"]
    G -->|是| R["放行并说明遗留问题"]
    G -->|否| X["退出码 2，报告交回 agent"]
```

首次接入且没有基线时，普通静态违规仅提示。检查器运行错误和命令超时通常也只提示。验证命令超时且缺少有效验证记录时，仍会按缺验证处理。Codex 后台建议会话直接放行。

- **只管本轮改动**：你之前手改留在工作区里的老违规，不会强迫 AI 去修。本轮删除、改名的文件同样计入改动集合，以触发 `files` 限定的命令与功能验证。
- **报告长度受控**：拦截报告按规则聚合（每条规则最多列 6 处位置），总长控制在 **2,200 字符内**，避免超过 Codex 约 2,500 token 的钩子输出上限被截断。末尾固定附带提醒：“不要用注释、noqa、@ts-ignore、eslint-disable 绕过，不要改 engine.toml 和基线”。
- **可配置项（`[hook]`）**：
  ```toml
  [hook]
  autofix = false      # 默认关：不在 AI 说完话后悄悄改文件（详见自动修复页）
  on_edit = "hard"     # Claude Code 编辑后检查："hard" | "all" | "off"
  receipt = "changes"  # 回执："changes"（有改动且通过时）| "always" | "never"
  ```
- **运行记录**：每次钩子运行都会往 `.engine/events.jsonl`（自动 gitignore，不含代码和文件路径）追加一条记录，供 `vibe-engine stats` 和 `vibe-engine report` 统计分析。

## 五、钩子抓包排查

如果怀疑钩子没触发或 Agent 传入的 JSON 异常，设置环境变量即可记录每一次钩子的原始输入与结果：

```bash
export VIBE_ENGINE_HOOK_LOG=/tmp/vibe-engine-hooks.jsonl
```

更多排查步骤见 [异常排查手册](../troubleshooting/debugging.md)。
