# 三道关卡（收工 · 提交 · CI）

同一份 `engine.toml`，在代码流转的三个节点运行同一套检查逻辑：**越靠前反馈越快，越靠后越难绕过。**

```mermaid
flowchart TB
    A["AI 改代码<br/>（Claude Code 改完单文件立即触发 PostToolUse）"] --> B
    B["① 收工关卡（hook）<br/>只检查本轮改过的文件"] --> C
    C["② 提交关卡（commit）<br/>检查暂存区快照 + 跑测试 + 规则自证"] --> D
    D["③ 远端 CI 关卡（ci + guard）<br/>全仓只读检查 + guard 对比主分支 + verify 强制真跑"] --> E["允许合并"]
    B -.->|"退出码 2：精简报告打回 AI"| A
    C -.->|"拒绝生成 commit"| A
    D -.->|"PR 构建失败"| A
```

## 一、三道关卡的职责与行为对比

| 维度 | ① 收工关卡（`hook`） | ② 提交关卡（`commit`） | ③ 远端 CI 关卡（`ci` + `guard`） |
| --- | --- | --- | --- |
| **触发主体与时机** | AI 准备结束一轮对话时，由 Claude Code / Codex 自动调用 `vibe-engine hook stop` | 开发者或 AI 运行 `git commit` 时，由 `.githooks/pre-commit` 触发 | 推送分支或提交 PR 时，在 GitHub Actions / GitLab CI 等**远端机器**自动运行 |
| **检查范围** | **仅本轮变动的文件**（含修改、新增、删除、改名） | **Git 暂存区（Staged）**真正要提交的内容 | **全仓库所有文件** |
| **静态检查** | AST / Ruff / ShellCheck / ast-grep / 注释 / 屏蔽 / 边界 / `[docs]`，跳过循环依赖。`[mypy].gates` 含 `hook` 时运行 Mypy | 全套静态规则 + `[mypy]` | 全套静态规则 + `[mypy]` |
| **`[[command]]` 动态命令** | 默认**不跑**（仅跑 `gates` 显式包含 `"hook"` 的快速命令） | 跑 `gates` 含 `"commit"` 的命令（默认包含） | 跑 `gates` 含 `"ci"` 的命令；**所有 `verify = true` 的命令无视 `gates` 一律真跑** |
| **基线处理** | 修掉存量时**自动收紧** | **只读**：发现基线富余时阻断，提示收紧并暂存基线 | **严格只读**：不改写基线；基线比现状宽松也算失败 |
| **额外防绕过检查** | ① 对比本轮开关快照，拦未经 `[[loosened]]` 记录的配置放宽与基线增长；② 拦冻结路径改动；③ 拦缺少有效哈希证据的 `verify = true` 功能 | ① 跑 `vibe-engine rules verify` 验证所有 `bad`/`good` 样例；② 不对比本地会话快照，也**不跑 `guard`** | ① 跑 `vibe-engine rules verify`；② 跑 **`vibe-engine guard --base origin/main`** 与主分支比对基线增长、配置放宽与冻结路径 |
| **能否被绕过** | 能：没装钩子、Codex 没信任、或同会话连拦 3 次触发安全阀放行 | 能：`git commit --no-verify` | **不能**（将 CI 设为分支保护的必需检查时） |

## 二、关键运行机制说明

### 1. `guard`、远端 CI 与本地 `commit` 的职责分工
- **CI 关卡指远端流水线**：在 GitHub Actions / GitLab CI 等远端机器上于 PR 或推送到主分支时运行，作为不可绕过的最终防线。
- **`guard` 是基线与规则完整性守卫**：`vibe-engine guard --base origin/main` 将当前分支的 `.engine/baseline.json` 和 `engine.toml` 与基准分支（如 `origin/main`）做差分对比。基线无合法理由增长、规则放宽缺少 `[[loosened]]` 记录、或触碰 `[[frozen]]` 路径时，直接以退出码 `1` 失败。
- **本地 `git commit` 不运行 `guard`**：本地提交触发提交关卡（`vibe-engine check --gate commit` + `vibe-engine rules verify`）。推送前如需本地预检 `guard`，可手动执行：
  ```bash
  vibe-engine guard --base origin/main
  ```

### 2. 收工钩子的状态与重试

收工钩子的快照和重试计数按仓库和会话保存在当前用户的私有临时目录中，七天后过期。缺少会话 ID 时检查全仓。普通检查失败、`engine.toml` 无法加载或基线损坏时，同一会话连续拦截三次，第四次放行并说明问题。缺少可读取的重试状态时，钩子使用 agent 提供的 `stop_hook_active` 标记释放重复拦截。提交关卡和 CI 仍会独立检查。

收工时，子模块的提交号、Git 状态和已变更文件内容共同决定本轮是否有改动。即使同一文件在会话开始前已经修改，再次编辑也会触发检查。只读取 Git 报告的变更路径，无法可靠读取时扩大检查范围。

### 3. 提交关卡的暂存区快照与临时目录管理
当工作区与暂存区不一致（如使用 `git add -p` 部分暂存，或存在未跟踪文件）时，`commit` 关卡会将 Git 暂存区导出到操作系统临时目录再运行静态检查与测试。源码、Python 类型存根、JS/TS 包清单、Markdown 文件和验证证据的文件范围均来自索引。若快照缺少 `.engine/baseline.json`，提交检查会使用本地基线。CI 只能看到提交中的基线，因此请一并暂存需要共享的基线。

- **磁盘占用与自动清理**：快照基于 Python 标准库临时目录创建，检查结束、进程退出时**立即自动删除**。对 `.venv`、`node_modules` 等被 `.gitignore` 忽略的大目录采用**符号链接（symlink）**复用，不复制依赖包。
- **清理系统临时目录的影响**：提交检查运行期间应保留其快照目录。系统清理临时目录时，收工钩子也可能失去会话状态。基线和验证记录保存在真实仓库内。

## 三、三语言在提交关卡快照模式下的细节差异

=== "Python"

    - 快照会自动设置 `PYTHONPATH` 指向临时目录里的源码根目录（`source_roots`），确保可编辑安装（`pip install -e .`）的包导入的是**暂存区版本**而非工作区版本。
    - `.venv` / `venv` 通过符号链接复用，因此 `pytest` 和 `[mypy]` 都能直接找到项目环境。
    - 快照里的 Mypy 自动禁用持久缓存，避免读写工作区的 `.mypy_cache` 造成串味。

=== "Shell"

    - 暂存区里的 `.sh`/`.bash`/`.ksh`/`.zsh` 脚本按暂存版本导出并保留执行权限，直接用 `ast-grep` 和 `shellcheck` 检查。
    - 如果 `[[command]]` 里调用了依赖 Git 历史的脚本（例如 `git describe`），因为快照里故意不包含 `.git` 且设置了 `GIT_CEILING_DIRECTORIES`，脚本会明确报错；这类命令请把 `gates` 设为 `["ci"]`。

=== "JS / TS"

    - `node_modules`（包括子目录如 `web/node_modules`）通过符号链接复用，无需重新 `npm install`。
    - **Monorepo 注意事项**：在工作区包互相引用的 Monorepo 里，`node_modules/@myorg/pkg` 往往是指向真实工作区目录的符号链接。如果你部分暂存且该包存在未暂存改动，快照模式会主动打印一条 `警告：` 列出受影响的包名（不阻断提交，但提醒你此时测试跑的是工作区版本而非暂存版本）。
    - **不要把会删除 `node_modules` 的命令**（如 `npm ci`）放进 `commit` 关卡，因为符号链接指向真实目录。

## 四、手动按关卡运行

```bash
vibe-engine check                 # 本地日常检查（默认：只拦新增，自动收紧基线）
vibe-engine check --gate hook     # 模拟收工关卡
vibe-engine check --gate commit   # 模拟提交关卡（工作区与暂存区不一致时自动走快照模式）
vibe-engine check --gate ci       # 模拟 CI 关卡（严格只读，不改基线，verify 命令强制真跑）
vibe-engine check --all           # 连基线内的存量一起列出（清理旧债时用）
```
