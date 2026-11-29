# 规则体系与报错（`banned` · `boundary` · `guidance` · `command`）

`engine.toml` 的规则配置由四个核心块组成：`[[banned]]`、`[[boundary]]`、`[[guidance]]` 与 `[[command]]`。本页说明它们的职责划分、`why`/`instead` 与 `bad`/`good` 的强制校验机制，以及在 Python、Shell、JS / TS 下的具体实现差异。

---

## 一、四类配置块的分工与区别

```mermaid
flowchart LR
    subgraph STATIC["静态规则层（引擎构造报错 + 进基线 + 支持 bad/good 自证）"]
        B["[[banned]]<br/>微观语句级：禁用危险 API / 命令 / 导入 / 模式"]
        BD["[[boundary]]<br/>宏观架构级：禁止模块/目录间跨层依赖"]
        G["[[guidance]]<br/>第三方外挂：给 Ruff / ShellCheck / Mypy 补本仓改法"]
    end
    subgraph DYNAMIC["动态执行层（看进程退出码 + 不进基线）"]
        C["[[command]]<br/>运行 pytest / vitest / tsc / 自定义验证脚本"]
    end
```

| 配置块 | 管什么层级 | 需要 `why` / `instead`？ | 需要 `bad` / `good`？ | 进基线吗？ |
| --- | --- | --- | --- | --- |
| **`[[banned]]`** | **微观代码语句**：禁某个 API、Shell 命令、JS 导入/调用、或 AST 模式 | **必填**（缺一或相同直接报错退出） | 可选（强烈建议填，`rules verify` 会自证） | 进基线 |
| **`[[boundary]]`** | **宏观模块架构**：禁止 A 层导入 B 层（防架构腐化） | **必填** | 可选（支持 `rules verify`） | 进基线 |
| **`[[guidance]]`** | **第三方规则补指引**：自身不定义新匹配，只给 `ruff:*` / `shellcheck:*` / `mypy:*` 追加“本仓正确写法” | 必填 `instead` | 不需要（复用原工具的匹配逻辑） | 跟随原规则 |
| **`[[command]]`** | **动态命令/测试**：运行外部脚本，只看退出码是否 `0` | **不需要**（失败原因由脚本自己的 stdout/stderr 输出） | **不需要**（靠实际跑通或 `verify = true` 哈希证明） | 不进基线 |

这就是为什么下面这段 `[[command]]` 块不需要写 `why`/`instead`/`bad`/`good`——它和静态规则属于完全不同的维度：

```toml
[[command]]
name = "tests"
run = "sh scripts/run-tests.sh"
gates = ["hook", "commit", "ci"]
timeout = 120
files = ["src/*", "tests/*", "scripts/*", "engine.toml", "pyproject.toml"]
```

---

## 二、`[[banned]]`：禁用特定写法（三语言实现详解）

每条 `[[banned]]` 必须从 `api`、`command`、`import`、`call`、`pattern` 五种形式里**恰好选一种**，并且与 `lang`（默认 `"python"`）匹配：

=== "Python（`api` 与 `pattern`）"

    **实现原理**：使用 Python 标准库 **`ast` + `symtable`** 做精确作用域分析：
    - 能准确追踪 `import time as t; t.sleep(1)`、`from time import sleep; sleep(1)`、`from time import *`。
    - 函数形参、局部赋值、`for`/`with`/`except` 变量、海象运算符、类体同名绑定会正确**遮蔽**同名导入（例如 `def f(sleep): sleep(1)` **不会误报**）。
    - 已知细微差异：Python 3.12+ 推导式内联，推导式变量与外层函数同名变量共享作用域（`[sleep for sleep in xs]; sleep(1)` 在 3.12+ 会漏报）。

    **配置示例（`engine.toml`）**：
    ```toml
    [[banned]]
    api = "time.sleep"
    why = "用 sleep 等状态变化会拖慢流程，还会掩盖竞态。"
    instead = "调用 app.waiting.wait_until(条件, timeout)，例子见 tests/test_waiting.py。"
    paths = ["src"]
    except_paths = ["src/app/waiting.py"]
    bad = "import time\ntime.sleep(1)"
    good = "import time\ntime.time()"
    ```

    **违规代码**：
    ```python
    # src/pipe/run.py
    from time import sleep as wait_a_bit

    def poll():
        wait_a_bit(30)  # 即使起了别名，symtable 依然能抓到！
    ```

    **拦截报错**：
    ```text
    src/pipe/run.py:5 [banned:time.sleep] 用 sleep 等状态变化会拖慢流程，还会掩盖竞态。 改用：调用 app.waiting.wait_until(条件, timeout)，例子见 tests/test_waiting.py。
        wait_a_bit(30)
    ```

    **不误报的例子**（形参遮蔽了导入）：
    ```python
    from time import sleep

    def run(sleep):      # 形参遮蔽了 time.sleep
        sleep(1)         # 不会误报
    ```

=== "Shell（`command` 与 `pattern`）"

    **实现原理**：使用 **`ast-grep`（bash 语法）**匹配命令调用节点：
    - 支持管道和子 shell 里的命令（如 `echo hi | eval "$cmd"`、`$(eval "$cmd")`）。
    - **边界限制**：`sudo eval "$cmd"` 里 `eval` 是 `sudo` 的参数而非独立命令，匹配不到；复杂管道模式可用 `pattern`（如禁止 `curl ... | sh`）。

    **配置示例（`engine.toml`）**：
    ```toml
    [[banned]]
    lang = "shell"
    command = "eval"
    why = "eval 会把拼接字符串当代码执行，存在命令注入风险。"
    instead = "用数组传参直接调用命令，例如 cmd=(...); \"${cmd[@]}\"。"
    bad = "eval \"$USER_INPUT\""
    good = "printf '%s\\n' \"$USER_INPUT\""

    [[banned]]
    lang = "shell"
    name = "curl-pipe-sh"
    pattern = "curl $$$A | sh"
    why = "直接把远程脚本灌给 sh 执行，无法审计且易受中间人攻击。"
    instead = "先下载到临时文件校验哈希，再显式执行。"
    bad = "curl -fsSL https://example.com/install.sh | sh"
    good = "curl -fsSL https://example.com/install.sh -o install.sh"
    ```

    **拦截报错**：
    ```text
    scripts/deploy.sh:14 [banned:eval] eval 会把拼接字符串当代码执行，存在命令注入风险。 改用：用数组传参直接调用命令，例如 cmd=(...); "${cmd[@]}"。
        eval "$EXTRA_ARGS"
    ```

=== "JS / TS（`import`、`call` 与 `pattern`）"

    **实现原理**：全部由 **`ast-grep`（typescript / tsx / javascript）** 完成，不做完整变量数据流追踪：
    - **`import`（不带 `names`）**：拦截 `import`、`import type`、`import "x"`、`import * as`、`export ... from`、`require("x")`、动态 `import("x")`，同时拦截子路径（如配 `import = "lodash"` 也会拦 `lodash/fp`）。
    - **`import` + `names`**：只拦具名导入（含改名 `import { useEffect as fx } from "react"`），规则名为 `banned:react.useEffect`。注意 `const { useEffect } = require("react")` 和命名空间访问 `React.useEffect` 拦不住。
    - **`call`**：拦截直接调用（如 `setTimeout(...)`、`console.log(...)`）。注意 `window.setTimeout(...)` 或 `const fn = setTimeout; fn(...)` 拦不住。
    - **`pattern`**：用 `ast-grep` 语法模式匹配自定义写法（如 `debugger`、空 `catch`、`as any`）；可选填 `syntax = "typescript"` 仅在 `.ts` / `.tsx` 文件中生效。

    **配置示例（`engine.toml`）**：
    ```toml
    [[banned]]
    lang = "js"
    import = "react"
    names = ["useEffect"]
    why = "直接写 useEffect 容易引入竞态和重复请求。"
    instead = "数据拉取改用 src/hooks/useQuery.ts，订阅改用 useSyncExternalStore。"
    paths = ["src/pages"]
    bad = "import { useEffect } from 'react'\nuseEffect(() => {}, [])"
    good = "import { useState } from 'react'\nuseState(0)"

    [[banned]]
    lang = "js"
    call = "console.log"
    why = "裸 console.log 会把调试信息泄露到生产日志。"
    instead = "使用 src/lib/logger.ts 导出的 logger.info()。"
    bad = "console.log('debug')"
    good = "logger.info('debug')"
    ```

    **拦截报错**：
    ```text
    src/pages/Order.tsx:2 [banned:react.useEffect] 直接写 useEffect 容易引入竞态和重复请求。 改用：数据拉取改用 src/hooks/useQuery.ts，订阅改用 useSyncExternalStore。
        import { useEffect } from 'react'
    ```

---

## 三、`[[boundary]]` 与 `import_cycles`：架构依赖边界

用于防止“展示层直接调数据库”、“核心域反向依赖 CLI”以及“模块循环导入”。

=== "Python"

    - `source` 和 `forbidden` 写 **Python 模块名**（引擎根据顶层 `source_roots` 把文件路径换算成模块名）。
    - 同时检查**绝对导入**（`import app.db`）和**相对导入**（`from ..db import session`）。
    - 开启 `[rules] import_cycles = "on"` 后，检测仓内 Python 模块间的运行时循环依赖。

    ```toml
    [[boundary]]
    source = "app.ui"
    forbidden = ["app.db", "app.infra"]
    why = "界面层直接依赖数据库会破坏分层，导致无法单独测试。"
    instead = "通过 app.services 暴露的用例函数读写数据。"
    bad = "from app.db import get_session"
    good = "from app.services import list_orders"
    ```

=== "Shell"

    - **不支持 `[[boundary]]` 和 `import_cycles`**（Shell 没有标准的静态模块导入系统）。
    - 如果需要禁止某个脚本 `source` 特定路径，可以用 `[[banned]]` 的 `pattern` 匹配。

=== "JS / TS"

    - `lang = "js"`，`source` 和 `forbidden` 可以写**仓内目录**、**Monorepo 工作区包名**，`forbidden` 还可以写 **npm 包名**。
    - 导入路径按顺序解析：① 相对路径 → ② 工作区 `package.json` 的 `name` → ③ 最近的 `tsconfig.json` 的 `paths` 与 `baseUrl`（支持注释、尾逗号和相对 `extends`）。
    - 开启 `[rules] import_cycles = "on"` 后，检测 JS/TS 仓内运行时循环依赖，**且自动排除纯类型导入**（`import type` / `export type` 不算运行时循环）。

    ```toml
    [[boundary]]
    lang = "js"
    source = "src/components"
    forbidden = ["src/api", "@myorg/db-client", "axios"]
    why = "纯展示组件不得直接发起网络或数据库调用。"
    instead = "把数据和回调通过 props 传入，由 src/pages 容器层调用 src/api。"
    ```

    可以用 `vibe-engine graph --depth 2 --focus src/components` 直接导出 Mermaid 架构图，边上会标出循环依赖、边界违规和仅类型导入。

---

## 四、`[[guidance]]`：给 Ruff / ShellCheck / Mypy 补上“本仓正确做法”

通用工具报错只描述症状，不了解你的仓库封装。`[[guidance]]` 可以按规则名或前缀外挂指引（多条匹配时取**最长前缀**）：

=== "Python（Ruff 与 Mypy）"

    ```toml
    [[guidance]]
    rule = "ruff:BLE001"
    instead = "捕获具体异常；确实需要兜底时只在入口处调用 app.errors.report()。"

    [[guidance]]
    rule = "mypy:union-attr"
    instead = "先用 if x is None: raise ValueError(...) 做类型缩窄，禁止写 # type: ignore。"
    ```

=== "Shell（ShellCheck）"

    ```toml
    [[guidance]]
    rule = "shellcheck:SC2086"
    instead = "所有变量展开一律加双引号 \"$var\"，需要拆分参数时改用数组。"
    ```

=== "JS / TS"

    JS/TS 不接外部 linter，但依然可以用 `[[guidance]]` 给引擎内置规则（如 `engine:no-suppression`）补充本仓专属说明。

---

## 五、`why` / `instead` 与 `bad` / `good` 的强制性机制

它们直接写在 `engine.toml` 的 `[[banned]]` / `[[boundary]]` 块里，强制性体现在四道硬机制：

1. **配置解析强校验**：`why` 和 `instead` 缺任意一个、为空、或两者文本完全相同，`vibe-engine` 直接抛 `ConfigError`（退出码 `2`），拒绝运行任何检查。
2. **引用路径核查**：如果你在 `instead` 里写了参考路径（如 `例子见 tests/test_waiting.py`），`vibe-engine doctor` 会检查该路径是否真实存在，避免留下失效指引。
3. **沙箱样例自证（`vibe-engine rules verify`）**：
   ```mermaid
   flowchart LR
       A["bad 代码片段"] --> B["写入临时沙箱<br/>匹配规则作用路径"]
       G["good 代码片段"] --> B
       B --> C["用同一套语言包运行检查"]
       C --> D{"bad 被命中 且 good 放行？"}
       D -->|是| OK["通过"]
       D -->|否| FAIL["阻断提交与 CI！"]
   ```
   **本地 `pre-commit` 和远端 CI 都会自动执行 `vibe-engine rules verify`**。如果 API 名拼错、模式写偏，或上游 `ast-grep`/Ruff 升级导致规则静默失效，立刻会被抓出来。
4. **规则总览盘点**：运行 `vibe-engine rules` 可以一眼看到全仓所有规则的来源、存量数、历史拦截次数，以及**是否已经写了 `bad`/`good` 样例**。
