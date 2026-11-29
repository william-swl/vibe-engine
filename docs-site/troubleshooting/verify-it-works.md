# 如何判断 `vibe-engine` 正在按预期发挥作用

很多工程工具最怕“以为装好了，其实一直在空转”。这一页给你一套 **4 步冒烟验证清单**，帮你用确定性的证据确认：**环境、规则、三道关卡和长期效果都在真实工作。**

---

## 第 1 步：体检环境与接入状态（`vibe-engine doctor`）

在仓库根目录运行：

```bash
vibe-engine doctor
```

重点确认这 6 项输出全部健康（无待办警告）：

1. **引擎 Python 版本**：第一行会打印 `vibe-engine` 自身运行的 Python 版本。确认它 **≥ 你项目代码使用的 Python 版本**（否则高版本语法文件会跳过 AST 检查）。
2. **各语言文件数与依赖工具**：确认识别到了你仓里的 Python / Shell / JS 文件，且对应工具（`ruff`、`ast-grep`、`shellcheck`、以及开启 `[mypy]` 时的项目 `mypy`）均处于可用状态。
3. **基线状态**：确认 `.engine/baseline.json` 已存在。首次接入且没有基线时，普通静态违规仅提示。冻结路径改动、命令失败、未记录的放宽和缺少有效验证记录仍会拦截。
4. **Agent 钩子与 Codex 信任**：
   - Claude Code：确认钩子已注册且项目级/用户级没有重复安装；
   - Codex：确认钩子状态显示为**已审查并信任**（未信任时 Codex 不会运行任何钩子）。
5. **路径与功能地图核对**：确认 `instead` 里引用的参考文件存在、`docs/feature-map.md` 与 `verify = true` 命令一一对应。
6. **Skill 副本新鲜度**：确认 `.claude/skills/` 和 `.agents/skills/` 没有过期。

---

## 第 2 步：确认每条规则真的能命中（`rules` & `rules verify`）

```bash
# 查看全仓规则清单、存量数、历史拦截数、是否写了 bad/good 示例
vibe-engine rules

# 在临时沙箱里逐条验证 bad 被命中、good 不误伤
vibe-engine rules verify
```

如果 `vibe-engine rules` 里发现某条自定义规则既没有 `bad`/`good` 示例、历史命中数又是 0，就需要警惕它可能因为路径/API 名写错而处于“静默失效”状态——补上 `bad`/`good` 后再跑 `rules verify`。

---

## 第 3 步：做一次 2 分钟的三道关卡实弹演练

光看配置不够，最好亲手“故意触发一次拦截，再还原”，眼见为实。按你的仓库语言选下面任意一行违规代码塞进业务文件里（**不要动测试豁免目录**）：

=== "Python"

    ```python
    # 在任意受检查的 .py 文件里临时加上一行就地屏蔽
    _smoke_test = 1  # noqa: F841
    ```

=== "Shell"

    ```bash
    # 在任意受检查的 .sh 文件里临时加上一行就地屏蔽
    # shellcheck disable=SC2034
    _smoke_test=1
    ```

=== "JS / TS"

    ```ts
    // 在任意受检查的 .ts / .js 文件里临时加上一行就地屏蔽
    // @ts-ignore
    const _smokeTest = 1;
    ```

然后依次验证三道关卡：

### ① 验证收工关卡（Hook）
- 让 Claude Code 或 Codex 在对话里把上面那行写入文件并尝试结束回答。
- **符合预期的表现**：
  - AI 准备收工时被**强制打回**（stderr 出现 `[engine:no-suppression]`），不会直接把带屏蔽注释的代码交给你；
  - AI 删掉违规行后再次收工，看到一行类似 `本轮改了 1 个文件，新增 0 处违规…` 的回执（默认 `[hook] receipt = "changes"`）；
  - `.engine/events.jsonl` 里多出一条最新记录。
- 想看原始输入输出证据，可在启动 Agent 前加：
  ```bash
  export VIBE_ENGINE_HOOK_LOG=/tmp/vibe-engine-hooks.jsonl
  ```

### ② 验证本地提交关卡（Pre-commit）
- 手动保留上面那行违规代码，执行：
  ```bash
  git add <该文件>
  git commit -m "test: verify pre-commit gate"
  ```
- **符合预期的表现**：`git commit` 被 `.githooks/pre-commit` **直接拒绝**，终端打印 `[engine:no-suppression]` 报错，且不会生成新提交。
- 验证完后记得 `git checkout -- <该文件>` 还原。

### ③ 验证远端 CI 关卡（CI + Guard）
- 先在本地模拟 CI 检查和基线守卫：
  ```bash
  vibe-engine check --gate ci
  vibe-engine guard --base origin/main
  ```
- 再确认你的 GitHub Actions / GitLab CI 流水线里跑了这两条命令，并且已被设为 `main` 分支保护的 **Required status check**（否则远端也能绕过）。

---

## 第 4 步：长期观察工具是不是真的在产生价值

接入跑了一两周后，用这两条命令复盘真实效果：

```bash
# 看收工钩子拦了多少次、AI 在同一会话里自己改好的比例是多少、平均耗时多少
vibe-engine stats

# 找出 AI 在多个会话里反复触犯的规则（说明 instead 指引写得不够清楚，或需要从 API 设计上根治）
vibe-engine stats --attention

# 生成可视化网页，看基线趋势曲线是否在持续下降
vibe-engine report
```

如果 `stats` 显示拦截率稳定、同会话自愈率高、`report` 里的基线曲线稳步往下走，说明 `vibe-engine` 正在健康发挥作用。
