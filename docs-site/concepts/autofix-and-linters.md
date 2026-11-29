# 自动修复（`vibe-engine fix`）与通用 Linter 的边界

`vibe-engine fix` 负责安全地自动修复确定性高、不改变业务语义的问题（如未使用的导入、Shell 变量补双引号、可唯一确定的文档根路径链接）。本页说明它在各语言中的实现机制、与 AI Agent 的协作通路，以及 `[hook] autofix` 默认关闭的设计考量。

---

## 一、端到端实例：以 Python 未使用导入（`ruff:F401`）为例

### 1. 触发违规
AI 写业务代码时顺手多导了一个未使用的 `sys`：

```python
# src/api/user.py
import os
import sys
from datetime import datetime

def get_current_date() -> str:
    return f"{os.getenv('ENV', 'dev')}:{datetime.now().isoformat()}"
```

运行 `vibe-engine check`（或收工钩子触发）时拦截：

```text
src/api/user.py:2 [ruff:F401] `sys` imported but unused
    import sys
可自动修复：运行 vibe-engine fix --rule ruff:F401 --path src/api/user.py
```

### 2. 预览与执行修复

```bash
# 先预览将要执行的底层命令，不改动任何文件
vibe-engine fix --rule ruff:F401 --path src/api/user.py --dry-run

# 正式执行安全修复
vibe-engine fix --rule ruff:F401 --path src/api/user.py
```

### 3. 底层行为与闭环复检
1. 引擎**强制追加 `--no-unsafe-fixes`**（即使目标仓自己的 `pyproject.toml` 里开了 `unsafe-fixes = true`，`vibe-engine` 也绝不执行有语义风险的修复），并把目标文件逐个列出传给 Ruff，绝不波及无关目录：
   ```bash
   python -m ruff check --fix --select F401 --force-exclude --no-unsafe-fixes --exit-zero -- src/api/user.py
   ```
2. 文件中的 `import sys` 被安全移除，`os` 和 `datetime` 保持原样。
3. 修复完成后，**引擎立即自动重新跑一遍 `check`**，确认修复后的代码通过检查且没有引入次生语法错误。

---

## 二、不同语言的自动修复实现细节

`vibe-engine fix` 并不是对所有语言都一样，底层按语言分派：

=== "Python（Ruff 安全修复）"

    - **支持范围**：所有被 Ruff 标记为**安全可修复（safe fix）**的规则（如 `F401` 未使用导入、`UP` 现代化语法、`SIM` 简化写法等）。
    - **底层命令**：
      ```bash
      ruff check --fix --select <CODES> --force-exclude --no-unsafe-fixes --exit-zero -- <files...>
      ```
    - **不会自动修的**：自定义 `[[banned]]`、`[[boundary]]`、`mypy:*`、`engine:*`（这些涉及业务逻辑或架构调整，必须由人或 AI 理解后改写）。

=== "Shell（ShellCheck Diff 补丁）"

    - **支持范围**：ShellCheck 能生成自动补丁的规则（例如 `SC2086` 给变量加双引号、`SC2006` 把反引号换成 `$(...)`），并遵守 `engine.toml` 里的 `[shellcheck] severity` 最低级别。
    - **底层命令**：逐文件生成 unified diff 并通过 `git apply -`（非 Git 目录降级为 `patch -p1 -s`）精准应用：
      ```bash
      shellcheck -f diff -S info --include=SC2086 -- scripts/deploy.sh | git apply -
      ```
    - **示例**：
      ```bash
      # 修复前（scripts/deploy.sh）
      cp $SRC $DST

      # 运行 vibe-engine fix --rule shellcheck:SC2086 --path scripts/deploy.sh 后
      cp "$SRC" "$DST"
      ```
    - 如果补丁因上下文冲突无法应用，引擎会保留原文件并提示手动处理。

=== "JS / TS（不提供自动修复）"

    - **实现现状**：`vibe-engine` 在 JS / TS 中不接入 ESLint 或 Biome，只运行引擎自带的 `ast-grep` 规则（屏蔽禁令、注释、禁用导入/调用、依赖边界、循环依赖），这些都属于需要理解业务意图的规则，因此 **`vibe-engine fix` 对 JS / TS 不执行自动修改**。
    - 如果项目需要自动格式化/修复 JS 代码，可继续使用项目自己的 `eslint --fix` / `biome check --write` / `prettier --write`。

=== "Markdown 文档（`docs:absolute-link`）"

    - 当启用 `[docs] enabled = true` 后，如果文档里写了可唯一确定仓内目标的根路径链接（如 `[指南](/docs/guide.md)`），`vibe-engine fix --rule docs:absolute-link` 会用**原子临时文件替换**把它直接改成相对路径（如 `[指南](guide.md)`）。
    - 若存在多个同名候选目标，引擎不会瞎猜，而是提示由作者手动确认。

---

## 三、`vibe-engine fix` 与 AI Agent 的协作通路

AI 在日常开发中可以通过以下三条路径感知并执行自动修复：

1. **收工拦截报告直接给出命令**：当 AI 写出的代码触发了可安全修复的规则时，收工钩子（`hook stop`）的报告里会直接附带类似 `运行 vibe-engine fix --rule ruff:F401` 的指令。AI 读到后会在当前对话里直接调用终端执行。
2. **问题浏览器一键派单**：`vibe-engine report` 生成的网页里，右侧面板为每批可自动修复的存量问题都生成了限定好文件路径的命令和“可复制给 AI 的修复任务”。
3. **可选的收工静默自愈（`[hook] autofix = true`）**：开启后，钩子会在收工最终校验前，自动先把本轮改动文件里所有可安全修复的违规修掉，再做核验。

---

## 四、`[hook] autofix` 默认关闭的设计考量

在 `engine.toml` 里，`[hook] autofix` 默认是 `false`：

```toml
[hook]
autofix = false  # 默认关闭
```

原因很务实：**开启后，它会在 AI 已经说完话、以为工作结束之后，偷偷改写磁盘上的文件。** 这会带来两个可预期的副作用：

1. **AI 上下文与磁盘真实状态漂移**：AI 刚在回复里总结完“我改了第 10~20 行”，钩子在后台删掉了第 2 行的导入，导致文件行号整体上移；下一轮对话 AI 按记忆生成补丁时，更容易定位偏移或产生冲突。
2. **人类审 Diff 时人机改动混杂**：你很难一眼分辨某行改动是 AI 写的业务逻辑，还是钩子顺手触发的格式化/简化修复。

因此，`vibe-engine` 选择把**默认行为做得更克制、可预期**：报出可修复项让 AI 或你显式运行 `vibe-engine fix`；如果你明确接受收工自动改文件，再手动开启 `[hook] autofix = true` 即可。
