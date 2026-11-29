# 底层实现原理

理解 `vibe-engine` 的底层机制，能帮你一眼看穿它在检查什么、为什么这么快、以及遇到意外时该去哪里查。

## 1. 一次 `vibe-engine check` 内部发生了什么

当你运行 `vibe-engine check`（或由收工钩子、Git 提交钩子、CI 触发）时，引擎按固定流水线执行：

```mermaid
flowchart TD
    A["读取并校验 engine.toml<br/>合并 extends 共享规则"] --> B["扫描目标文件<br/>按 paths / exclude 与扩展名分派"]
    B --> PY["Python 语言包<br/>tokenize + ast + symtable + ast-grep + Ruff"]
    B --> SH["Shell 语言包<br/>ast-grep(bash) + ShellCheck"]
    B --> JS["JS/TS 语言包<br/>ast-grep(ts/tsx/js) + tsconfig/workspace 解析"]
    B --> EX["可选专项检查<br/>[mypy] · import_cycles · [docs]"]

    PY --> V["汇总为统一 Violation 列表<br/>(rule, path, line, message, source_line)"]
    SH --> V
    JS --> V
    EX --> V

    V --> BL["与 .engine/baseline.json 指纹比对<br/>分离：新增(new) vs 存量(baseline)"]
    BL --> SHRINK{"本地/收工且<br/>有存量被修掉？"}
    SHRINK -->|是| W["原子重写 baseline.json<br/>自动收紧额度"]
    SHRINK -->|否| CMD["按关卡运行 [[command]]<br/>检查退出码与 verify 证据"]
    W --> CMD
    CMD --> OUT["输出带 why + instead 的报告<br/>决定放行(0) 或 阻断(非0)"]
```

关键设计原则只有一条：**所有静态检查都必须是确定性的（Deterministic），绝不调用大模型**。包括注释意图分流、作用域分析、依赖边界判定、基线指纹计算，全都是纯静态/词法/语法树或外部确定性 CLI 完成的，因此同一份代码跑一百次结果完全一致。

## 2. 三种语言的底层实现差异

`vibe-engine` 在 `src/vibe_engine/languages/` 下为每种语言维护一个独立的语言包，认领各自的扩展名，但输出完全统一的 `Violation` 结构：

=== "Python"

    - **认领扩展名**：`.py`、`.pyi`
    - **词法与语法树**：直接使用运行 `vibe-engine` 的 Python 标准库 **`tokenize`**（提取注释与屏蔽标记）、**`ast`**（提取裸字符串、docstring、导入、调用）和 **`symtable`**（精确分析作用域、别名导入 `import x as y`、`from x import *` 以及函数形参/局部赋值遮蔽）。
    - **通用模式匹配**：只有当你写了 `pattern = "..."` 规则时，才调用 **`ast-grep`**。
    - **外部工具**：
      - **Ruff**：通过当前环境内置的 `ruff` 产出 `ruff:<代码>`；`vibe-engine fix` 强制加 `--no-unsafe-fixes`。
      - **Mypy**（可选 `[mypy]`）：调用**目标项目自己环境**里的 Mypy，解析 JSON/文本输出，产出 `mypy:<错误码>`，并像静态规则一样纳入基线。

=== "Shell"

    - **认领扩展名**：`.sh`、`.bash`、`.ksh`、`.zsh`（不含无扩展名脚本）
    - **语法树与模式匹配**：通过 **`ast-grep`**（`language: bash`）一次性提取注释节点（`kind: comment`）、禁用命令（`command = "eval"`）和自定义 `pattern`。
    - **外部工具**：
      - **ShellCheck**：由 `shellcheck-py` 提供，产出 `shellcheck:SCxxxx`。注意 **`.zsh` 文件会自动跳过 ShellCheck**（因为 ShellCheck 原生不支持 zsh 语法），但注释和 `banned` 规则照常运行。
      - **`vibe-engine fix`**：调用 `shellcheck -f diff` 生成补丁，再用 `git apply -`（非 Git 目录用 `patch -p1`）应用。
    - **不实现的部分**：不提供 `[[boundary]]`（Shell 没有标准模块依赖图）和 `import_cycles`。

=== "JS / TS"

    - **认领扩展名**：`.js`、`.jsx`、`.mjs`、`.cjs`、`.ts`、`.tsx`、`.mts`、`.cts`（自动跳过 `node_modules`、`dist`、`build`、`.next`、`.turbo`、`coverage`、`out`、`*.min.js`）。
    - **语法树与模式匹配**：全部由 **`ast-grep`**（`typescript`、`tsx`、`javascript` 三种语法）完成，提取注释、紧贴 `export` 的 JSDoc、`import`/`export`/`require()`/动态 `import()` 来源字符串，以及 `call`/`pattern` 匹配。
    - **模块路径解析（`jsresolve.py`）**：按固定优先级解析导入目标，用于 `[[boundary]]` 和 `import_cycles`：
      1. 相对路径（`./`、`../`）
      2. Monorepo 工作区包名（扫描仓内所有 `package.json` 的 `name`）
      3. 离当前文件最近的 `tsconfig.json` 中的 `paths` 与 `baseUrl`（支持 JSONC 注释、尾逗号和相对路径 `extends`）
      4. 解析不了的裸包名视为外部 npm 依赖。
    - **类型导入区分**：`import_cycles` 会专门识别 `import type` / `export type`，纯类型循环不算运行时循环依赖。
    - **不实现的部分**：不接 ESLint / Biome，也不提供 `vibe-engine fix` 自动修复；TypeScript 类型检查通过 `[[command]]` 跑 `tsc --noEmit` 实现。

## 3. 四个关键工程机制是怎么落地的

### 机制 A：不绑行号的存量基线（`baseline.py`）
`.engine/baseline.json` 不记录“第几行”，而是按 **`(规则名, 相对文件路径, 该行去除首尾空白后的代码文本) → 出现次数`** 存储。所以你在文件里上下挪动代码块、增删空行，都不会让存量变成“新增违规”。

### 机制 B：暂存区独立快照（`staged.py`）
在 `git commit` 触发提交关卡时，如果你的工作区有未暂存改动或未跟踪文件，引擎会把 Git 暂存区（Index）导出到一个系统临时目录里再跑检查和测试：
- 从 Git 索引读取静态检查和验证哈希的文件清单。通过符号链接复用被 `.gitignore` 忽略的 `.venv` 和 `node_modules`，省去复制依赖的成本。
- 去掉 `GIT_INDEX_FILE` 等钩子环境变量并设置 `GIT_CEILING_DIRECTORIES`，避免测试里的 git 命令误读或污染真实仓库。
- 把 `PYTHONPATH` 指向快照里的源码目录，确保可编辑安装的 Python 包导入的是**暂存版本**而非工作区版本。
- 检查结束、进程退出时**自动清理临时目录**，不会越积越大。

### 机制 C：配置放宽防绕过（`loosening.py` + `statefiles.py`）
- **本地收工阶段**：每轮对话开始时，`hook prompt` 把当前的 `engine.toml`（含仓内 `extends` 文件）和 `.engine/baseline.json` 快照存到当前用户的私有临时目录（以仓库绝对路径和 `session_id` 计算文件名，七天后过期）。收工时 `hook stop` 把解析后的前后配置做语义对比，只要发现关开关、缩范围、删规则、减命令、加排除项或基线增长，且本次改动中没有对应的 `[[loosened]]` 记录，立刻以退出码 2 打回。
- **远端 CI 阶段**：CI 没有本地会话，改由 `vibe-engine guard --base origin/main` 直接拿当前分支与主分支的 Git 历史对比。

### 机制 D：文件内容哈希验证证据（`evidence.py` + `verifying.py`）
对于 `verify = true` 的命令，`vibe-engine verify <name>` 在执行命令**之前**先对 `files` 匹配到的全部文件流式计算内容哈希；命令以退出码 0 结束后，**再算一次**内容哈希：
- 两次哈希一致 → 把哈希摘要和命令输出末尾写入 `.engine/evidence/<name>-<hash>.json`。
- 运行期间文件被改动 → 本次验证作废，不写凭证。
- 命令退出码非 0 → 立即作废同一内容的旧凭证。
- 之后只要覆盖范围内的任何文件改了一个字节、被删除或被重命名，哈希立刻对不上，收工钩子就会拦截并要求重跑验证。

## 下一步

现在你已经清楚了全貌，去 [快速开始](../getting-started.md) 把它装到你的第一个仓库里跑一遍。
