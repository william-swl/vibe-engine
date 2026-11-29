# 异常排查与解决方案手册

当 `vibe-engine` 没有按照你的预期拦截、或者出现意外报错时，先跑一条总诊断命令：

```bash
vibe-engine doctor
```

然后对照下面的**症状索引**逐项定位。

---

## 一、AI 收工钩子完全没触发，或触发了但没拦截

| 症状 | 常见原因 | 排查与解决方法 |
| --- | --- | --- |
| **Codex 里写违规代码直接收工，毫无反应** | `.codex/hooks.json` 尚未在 Codex 中信任，或所在目录不是受信任项目 | 跑 `vibe-engine doctor` 查看 Codex 信任状态；在 Codex CLI 中执行 `/hooks` 或在桌面应用「设置 > 钩子」里审查并点击信任（每次钩子定义改动后需重新信任） |
| **Claude Code 桌面应用里提示找不到 `vibe-engine`** | 图形界面启动的应用 `PATH` 里通常不包含 `~/.local/bin` | 运行 `vibe-engine install-hooks` 写入**绝对路径**的用户级钩子（同时删掉项目级重复配置，避免跑两遍） |
| **收工时只看到一条提示，没有打回 AI** | 仓库还没有 `.engine/baseline.json`；或检查器自身报错/命令超时 | 没有基线时钩子刻意只提示不拦截，运行 `vibe-engine baseline` 即可；若是检查器报错或超时，按下面章节修复工具环境 |
| **钩子好像跑了，但不知道 AI 传了什么、为什么放行** | 可能是 Codex 内部只读“建议会话”（自动记为 `background` 放行），或 `UserPromptSubmit` 未安装导致改动集合计算偏差 | 开启原始抓包日志：`export VIBE_ENGINE_HOOK_LOG=/tmp/ce-hooks.jsonl`，复现一次后查看 JSONL 里每条记录的 `agent`、`outcome` 和原始输入 |
| **每次收工检查都跑了两遍** | 同时安装了项目级（`.claude/settings.json`）和用户级（`~/.claude/settings.json`）钩子 | 跑 `vibe-engine doctor` 确认重复项，只保留其中一套 |

---

## 二、静态规则没命中（漏报）或意外误报

=== "Python"

    - **症状：某个 `.py` 文件里的 `[[banned]]` / `[[boundary]]` / `docstring` 完全没生效，但 Ruff 照常报**
      - **原因**：运行 `vibe-engine` 的 Python 版本低于该文件使用的语法版本（如文件用了 Python 3.12 语法而引擎装在 Python 3.10），AST 解析失败后被跳过并输出提示。
      - **解决**：看 `vibe-engine doctor` 第一行的 Python 版本，用更新的 Python 重建 `vibe-engine` 虚拟环境。
    - **症状：`[[boundary]]` 规则写对了却永远不命中**
      - **原因**：`engine.toml` 顶层的 `source_roots`（默认 `["src", "."]`）没覆盖你的包根目录，导致引擎算出的模块名不对。
      - **解决**：把真实源码根目录加进 `source_roots`，再用 `vibe-engine rules verify` 和 `vibe-engine graph` 核对模块名。
    - **症状：函数里先用推导式变量同名，后面调用同名导入 API 没被拦**
      - **原因**：Python 3.12+ 推导式内联导致的标准库 `symtable` 已知差异（详见 [已知局限](../reference/limitations.md)）。
      - **解决**：避免在推导式里复用与受禁导入同名的局部变量。

=== "Shell"

    - **症状：`.zsh` 文件里明显的 ShellCheck 问题没报错**
      - **原因**：ShellCheck 原生不支持 zsh 语法，引擎会故意跳过 `.zsh` 的 ShellCheck，只跑 `ast-grep` 注释和 `[[banned]]` 规则。
    - **症状：没有扩展名的脚本（如 `bin/deploy`）完全没被检查**
      - **原因**：Shell 语言包按扩展名（`.sh`、`.bash`、`.ksh`、`.zsh`）认领文件，无扩展名脚本当前不支持。
    - **症状：`command = "eval"` 没拦住 `sudo eval "$cmd"`**
      - **原因**：在 bash 语法树里，`sudo eval` 的命令节点是 `sudo`，`eval` 只是参数。
      - **解决**：改用 `pattern` 规则精确匹配 `sudo eval $$$A`。
    - **症状：报错缺少 `ast-grep` 或 `shellcheck`**
      - **解决**：运行 `vibe-engine doctor` 检查 `ast-grep` 和 `shellcheck`。这两个工具随 `vibe-engine` 安装；如果用 pipx 安装却缺少它们，可先运行 `pipx reinstall vibe-engine`，再用 `doctor` 复查。

=== "JS / TS"

    - **症状：`[[banned]]` 的 `call = "setTimeout"` 没拦住 `window.setTimeout(...)` 或 `const fn = setTimeout; fn(...)`**
      - **原因**：`ast-grep` 匹配的是直接调用表达式，不做数据流别名追踪。
      - **解决**：需要同时拦截 `window.setTimeout` 时额外加一条 `call = "window.setTimeout"`。
    - **症状：`[[banned]]` 带 `names = ["useEffect"]` 没拦住 `const { useEffect } = require("react")`**
      - **原因**：`names` 仅覆盖 ES Module 具名导入；CommonJS 解构和命名空间访问（`React.useEffect`）需用不带 `names` 的 `import` 或 `pattern` 拦截。
    - **症状：`[[boundary]]` 路径别名（如 `@/api/...`）没解析出来**
      - **原因**：路径别名读取离当前文件最近的 `tsconfig.json` 中的 `paths` 与 `baseUrl`；如果 `extends` 指向了 `node_modules` 里的第三方包而非相对路径，或别名不在 `paths` 中，裸包名会被当作外部 npm 依赖处理。
      - **解决**：用 `vibe-engine graph --focus <路径>` 验证引擎实际解析出的依赖边。

---

## 三、`[mypy]` 与 `[[command]]` 相关异常

- **症状：启用 `[mypy]` 后报错找不到 mypy 或导入第三方库全部 `import-not-found`**
  - **原因**：`[mypy]` 默认依次查找项目里的 `.venv`、`venv` 和 `PATH`。如果你用了 `conda`、`pixi` 或非标准虚拟环境路径，引擎可能调用了错误的 `mypy`。
  - **解决**：在 `engine.toml` 里显式指定目标项目环境的启动命令：
    ```toml
    [mypy]
    enabled = true
    command = "/path/to/project/.venv/bin/python -m mypy"
    ```
- **症状：配置写完直接报 `ConfigError` 退出码 2**
  - **原因**：`engine.toml` 对字段名做严格校验（拼错字段名不会静默忽略），且 `[[banned]]` / `[[boundary]]` 缺少 `why`/`instead` 或两者相同、规则 `lang` 未在顶层 `languages` 中启用、或 `[[banned]]` 同时写了两种形式（如既写了 `api` 又写了 `pattern`）。
  - **解决**：按报错行号修正 `engine.toml`。

---

## 四、远端 CI 的 `guard` 失败排查

| CI 报错信息方向 | 原因 | 解决方法 |
| --- | --- | --- |
| **找不到 `origin/main` 或提示无法读取基准分支** | CI 检出代码用了浅克隆（`fetch-depth: 1`），没有主分支历史 | 在 GitHub Actions 的 `actions/checkout` 里设置 `fetch-depth: 0`，或先执行 `git fetch origin main` |
| **CI `check --gate ci` 报错“基线比现状宽松”** | 本地修掉了存量，但忘了把自动收紧后的 `.engine/baseline.json` 一起 `git add` 提交 | 本地跑一次 `vibe-engine check`，把更新后的 `.engine/baseline.json` 提交推送 |
| **CI `guard` 报错“基线无理由增长”** | 当前分支的 `baseline.json` 违规数大于 `origin/main`，且不属于新增规则/扩大范围/工具升级三种合法原因 | 修掉新增违规并回退 `baseline.json` 的增长 |
| **CI `guard` 报错“未记录的放宽”** | 修改了 `engine.toml` 放宽规则/命令，但未写 `[[loosened]]`，或 `what` 字段与拦截报告原文不完全一致 | 严格复制报错中 `what` 的原文写入本次提交的 `[[loosened]]` 块 |
| **CI 报错找不到 `extends` 里的共享规则文件** | `extends` 引用了仓库外的绝对路径或 `~/...`，远端 CI 机器上不存在该文件 | 把共享规则文件移入仓库内并使用相对路径引用 |
