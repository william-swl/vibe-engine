# 屏蔽禁令、注释禁令与 Docstring

AI 写代码遇到静态检查报错时，最常见、也最隐蔽的走捷径手段就是**在代码行尾加一条屏蔽注释**（比如 `# noqa`、`@ts-ignore`），或者留下一句“这里先临时绕一下”。

本页说明行内屏蔽禁令（`no_suppression`）、注释禁令（`comment_ban`）及白名单指令、确定性注释意图分流，以及 Python、Shell、JS / TS 三种语言的 Docstring 处理机制。

---

## 一、就地屏蔽禁令（`no_suppression`）

### 1. 行内屏蔽注释的原始用途与风险

在传统工程里，行内屏蔽注释原本是给人类工程师处理极端误报的“紧急逃生阀”，但在 AI 编程里经常被滥用：

| 屏蔽注释（以 Python 为例） | 原本绕过的工具 | AI 滥用它的后果 |
| --- | --- | --- |
| **`# noqa`**（No Quality Assurance） | 静态分析/Linter（Ruff、Flake8、pyflakes） | 把未使用的变量、宽泛异常捕获（`BLE001`）、易错默认参数直接藏起来 |
| **`# type: ignore`** | 静态类型检查器（Mypy、Pyright、Pyre） | 类型不匹配或可能为 `None` 时不修逻辑，直接让类型检查器闭嘴 |
| **`# pragma: no cover`** | 测试覆盖率统计（Coverage.py、pytest-cov） | 写不出复杂分支的单元测试，直接让覆盖率报告跳过这一段代码，造出“假高覆盖率” |

### 2. 三语言的禁用实现方式

在 `engine.toml` 的 `[rules]` 中，`no_suppression = true` 在默认档（`balanced`）和严格档（`strict`）下均**默认开启**。命中一律报 **`engine:no-suppression`**：

=== "Python"

    - **提取方式**：用 Python 标准库 `tokenize` 扫描全部注释 token（不会误伤字符串字面量里的 `"# noqa"`）。
    - **拦截清单**：`# noqa`、`# type: ignore`、`# pragma: no cover`（以及带具体错误码的变体如 `# noqa: F401`、`# type: ignore[union-attr]`）。

    ```python
    # 违规示例（全部被 engine:no-suppression 拦截）
    import sys  # noqa: F401
    user.email.lower()  # type: ignore[union-attr]
    if edge_case:  # pragma: no cover
        handle_edge()
    ```

=== "Shell"

    - **提取方式**：用 `ast-grep`（`language: bash`）提取所有 `kind: comment` 节点。
    - **拦截清单**：`# shellcheck disable=SC2086` 等任何 `# shellcheck disable=...` 屏蔽指令。

    ```bash
    # 违规示例（被 engine:no-suppression 拦截）
    # shellcheck disable=SC2086
    rm -rf $TARGET_DIR
    ```

=== "JS / TS"

    - **提取方式**：用 `ast-grep`（`typescript` / `tsx` / `javascript`）提取所有 `kind: comment` 节点（包括 TSX 里的 `{/* ... */}`）。
    - **拦截清单**：`@ts-ignore`、`@ts-expect-error`、`@ts-nocheck`、`eslint-disable`（含 `-next-line` / `-line`）、`biome-ignore`、`oxlint-disable`、`istanbul ignore`、`c8 ignore`、`v8 ignore`、`tslint:disable`。

    ```ts
    // 违规示例（全部被 engine:no-suppression 拦截）
    // @ts-ignore
    const total = order.price * order.count;

    /* eslint-disable-next-line @typescript-eslint/no-explicit-any */
    function parse(raw: any) { return raw; }
    ```

### 3. 防绕过兜底
如果 AI 发现写 `# noqa` 被拦，转而试图把 `engine.toml` 里的 `no_suppression = true` 改成 `false`，**放宽审计机制**会立即触发：收工钩子和 CI `guard` 会对比配置快照，没有显式 `[[loosened]]` 留痕直接阻断。详见 [放宽留痕与路径冻结](../guides/loosening-and-frozen.md)。

---

## 二、注释禁令（`comment_ban`）与工具指令白名单

在 `strict` 档位（或手动设置 `[rules] comment_ban = true`）下，引擎会启用 **`engine:comment-ban`**，禁止普通解释性注释和“临时借口”。如果你希望测试或文档目录允许注释，可以配豁免目录或正则白名单：

```toml
[rules]
comment_ban = true
comment_exclude = ["tests", "docs"]
allow_comment_patterns = ["Copyright", "SPDX-License-Identifier"]
```

### 1. 豁免的工具指令白名单

引擎只放行行业标准的机器指令，而且**要求格式绝对严格——一旦在指令后面追加自然语言解释，就会被判定为普通注释予以拦截**：

=== "Python"

    | 类别 | 合法放行（严格格式） | 违规被拦（带解释或属屏蔽） |
    | --- | --- | --- |
    | **文件头** | `#!/usr/bin/env python3`<br>`# -*- coding: utf-8 -*-` | `# 脚本说明：处理订单` |
    | **格式化** | `# fmt: off`<br>`# fmt: on`<br>`# fmt: skip` | `# fmt: off 这里为了对齐不要格式化` *(带解释，拦截)* |
    | **导入排序** | `# isort: skip`<br>`# isort: split` | `# isort: skip 临时跳过` *(拦截)* |
    | **分支覆盖率** | `# pragma: no branch` | `# pragma: no cover` *(属 `no-suppression`，硬拦截)* |
    | **旧式类型注释** | `# type: int`<br>`# type: (str, int) -> bool` | `# type: ignore` *(硬拦截)*<br>`# type: int 存年龄` *(带解释，拦截)* |
    | **编辑器/Notebook** | `# %%`<br>`# region` / `# endregion` | `# %% 开始清洗数据` *(拦截)* |

    *额外说明*：Python 中还会用 `ast` 拦截**当作注释用的裸字符串**（函数体中间凭空写一行 `"这里先这样做"`，既不是 docstring 也没赋值给变量）。

=== "Shell"

    | 类别 | 合法放行（严格格式） | 违规被拦 |
    | --- | --- | --- |
    | **Shebang** | `#!/usr/bin/env bash`（必须在第 1 行） | 第 2 行的 `#!/bin/sh` |
    | **ShellCheck 指令** | `# shellcheck source=./lib.sh`<br>`# shellcheck shell=bash`<br>`# shellcheck enable=all` | `# shellcheck disable=SC2086` *(硬拦截)*<br>`# shellcheck source=./lib.sh 加载公共库` *(带解释，拦截)* |
    | **头部说明块** | 紧跟第 1 行 shebang 的连续注释块（受 `docstrings` 控制） | 函数内部的普通 `# 解释说明` |

=== "JS / TS"

    | 类别 | 合法放行（严格格式） | 违规被拦 |
    | --- | --- | --- |
    | **Hashbang** | `#!/usr/bin/env node` | — |
    | **TS / JSX / 打包器指令** | `/// <reference types="vite/client" />`<br>`// @ts-check`<br>`/* @jsx h */`<br>`/* webpackChunkName: "chart" */` | `// @ts-ignore` *(硬拦截)*<br>`// @ts-check 开启检查` *(带解释，拦截)* |
    | **测试环境与格式化** | `/* eslint-env node */`<br>`/* global MY_VAR */`<br>`/** @jest-environment jsdom */`<br>`// prettier-ignore` | `// prettier-ignore 保持表格对齐` *(拦截)*<br>`{/* 临时注释掉按钮 */}` *(拦截)* |

### 2. 注释意图的确定性分流机制

注释意图分类**完全基于确定性的静态规则与正则匹配，不调用任何大模型**。

在 `src/vibe_engine/checks/shared.py` 里，引擎用固定的正则与语法特征把命中的注释分流为三类，给出不同的改错指引：

1. **标记临时方案的**（匹配 `TODO`、`FIXME`、`HACK`、`XXX`、“临时”、“暂定”等关键词）→ 报错指引：**要求现在当场改对，不要留债**。
2. **被注释掉的代码**（匹配常见赋值、函数调用、控制流语句结构）→ 报错指引：**要求直接删除（历史版本在 Git 里）**。
3. **其余解释性注释** → 报错指引：**要求先改掉它所辩解的不良写法（用清晰命名和结构自解释）**。

这样做既保证了毫秒级速度，也保证了同一段注释在收工、提交、CI 三道关卡下的判定结果绝对一致。

---

## 三、Docstring 的三语言实现与控制

Docstring 由 `[rules] docstrings` 单独控制（与 `comment_ban` 互不干扰），有三个可选值：

- `"allow"`（默认）：全部放行；
- `"public"`（`strict` 档位默认）：只放行公开接口的文档说明，私有/内部函数的拦截；
- `"ban"`：全部按 **`engine:docstring-ban`** 拦截。

因为三种语言对“什么是 Docstring”的语法定义完全不同，引擎做了针对性实现：

=== "Python"

    **识别机制**：原生 AST 节点——模块顶部、类体顶部、函数体顶部的第一条字符串字面量语句（`Expr(Constant(value=str))`）。

    ```python
    """模块级文档（public 模式放行）"""

    class OrderService:
        """公开类文档（public 模式放行）"""

        def create_order(self):
            """公开方法文档（public 模式放行）"""
            ...

        def _parse_raw(self):
            """私有方法文档（public 模式拦截！allow 放行，ban 拦截）"""
            ...
    ```

=== "Shell"

    **识别机制**：Shell 没有原生 docstring 语法。引擎约定将**紧跟第 1 行 shebang（若无 shebang 则从第 1 行起）的连续头部注释块**视作该脚本的 docstring。

    ```bash
    #!/usr/bin/env bash
    # 部署生产环境的辅助脚本。
    # 用法：./deploy.sh <env>
    # ↑ 这段紧跟 shebang 的连续头部注释被视为 docstring：
    #   docstrings = "allow" 或 "public" -> 放行
    #   docstrings = "ban"               -> 按 engine:docstring-ban 拦截

    set -euo pipefail

    # ↓ 空行之后、函数体前的普通注释不再算头部 docstring：
    #   comment_ban = true 时会被按 engine:comment-ban 拦截
    deploy() {
      echo "deploying..."
    }
    ```

=== "JS / TS"

    **识别机制**：通过 `ast-grep` 识别**自己独立占行、且下一行紧贴代码声明的 `/** ... */` JSDoc**。在 `public` 模式下，引擎专门检查该 JSDoc 是否紧贴在 `export` 导出声明之前：

    ```ts
    /** 公开导出函数的 JSDoc（public 模式放行） */
    export function calcTotal(price: number, qty: number): number {
      return price * qty;
    }

    /** 未导出的内部函数 JSDoc（public 模式拦截！allow 放行，ban 拦截） */
    function roundCents(n: number): number {
      return Math.round(n * 100) / 100;
    }

    /** 后面隔了空行或不贴着声明的注释，不算 JSDoc，走 comment_ban */

    const TAX_RATE = 0.1;
    ```
