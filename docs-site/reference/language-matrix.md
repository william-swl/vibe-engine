# Python / Shell / JS-TS 三语言实现细节总矩阵

这张总表把 `vibe-engine` 所有特性在 **Python**、**Shell**、**JS / TS**（配置中 `lang = "js"`）三种语言下的底层实现、支持边界和差异汇总到一处，方便快速对照。

| 特性维度 | Python（`python`） | Shell（`shell`） | JS / TS（`js`） |
| --- | --- | --- | --- |
| **认领扩展名** | `.py`。`.pyi` 只进入 Mypy | `.sh`、`.bash`、`.ksh`、`.zsh`（不含无扩展名脚本） | `.js`、`.jsx`、`.mjs`、`.cjs`、`.ts`、`.tsx`、`.mts`、`.cts` |
| **默认忽略目录** | 版本控制、依赖和缓存目录 | 同 Python | 通用忽略目录，以及 `build`、`dist`、`out`、`coverage`、`.next`、`.turbo` |
| **底层语法解析** | 引擎自身 Python 的 `tokenize` + `ast` + `symtable`；仅 `pattern` 用 `ast-grep` | `ast-grep`（`language: bash`） | `ast-grep`（`typescript`、`tsx`、`javascript`） |
| **禁用写法 `[[banned]]`** | `api = "time.sleep"`（跟踪别名与局部遮蔽）<br>`pattern` + `name` | `command = "eval"`（含管道/子 shell，不含 `sudo eval`）<br>`pattern` + `name` | `import = "react"`（含子路径、`require`、动态 `import`）<br>`import` + `names = ["useEffect"]`（仅 ES 具名导入）<br>`call = "setTimeout"`（仅直接调用）<br>`pattern` + `name`（可选 `syntax = "typescript"` 仅在 TS/TSX 生效） |
| **依赖边界 `[[boundary]]`** | **支持**：按模块名（基于 `source_roots`），覆盖绝对与相对导入 | **不支持** | **支持**：按目录、Monorepo 工作区包名、`tsconfig.json` `paths`/`baseUrl`，`forbidden` 可写 npm 包名 |
| **循环依赖 `import_cycles`** | **支持**：仓内运行时导入循环 | **不支持** | **支持**：仓内运行时循环，自动排除纯类型 `import type` / `export type` |
| **架构依赖图 `graph`** | **支持**（Mermaid 输出） | **不支持** | **支持**（边上区分循环、越界与仅类型导入） |
| **就地屏蔽 `no_suppression`** | `# noqa`、`# type: ignore`、`# pragma: no cover` | `# shellcheck disable=...` | `@ts-ignore`、`@ts-expect-error`、`@ts-nocheck`、`eslint-disable`、`biome-ignore`、`oxlint-disable`、`istanbul/c8/v8 ignore`、`tslint:disable` |
| **注释禁令 `comment_ban` 白名单** | shebang、编码声明、`fmt: off/on/skip`、`isort: skip/split`、`pragma: no branch`、旧式 `# type: int`、`# %%`、`# region`；额外拦截裸字符串 | 第 1 行 shebang、严格格式的 `# shellcheck source=/shell=/enable=`、头部说明块 | hashbang、`/// <reference>`、`@ts-check`、`@jsx`、`eslint-env`、`global`、`@jest-environment`、`@vitest-environment`、`prettier-ignore`、打包器魔法注释；拦截 TSX `{/* */}` |
| **Docstring 识别（`docstrings`）** | 模块/类/函数体顶部的原生 AST 字符串常量 | 紧跟第 1 行 shebang（或第 1 行起）的连续头部注释块（`allow`/`public` 均放行，`ban` 拦截） | 独立占行且紧贴代码声明的 `/** */` JSDoc（`public` 模式仅放行紧贴 `export` 的 JSDoc） |
| **通用 Linter 集成** | **Ruff**（`ruff:*`），默认 `F`、`E9`、`B`、`PLE`；检测到 pytest 时加选定 `PT`，`strict` 档加整个 `PT`；`strict` 或首次接入 Mypy 时加 `ANN001`/`ANN201` | **ShellCheck**（`shellcheck:SC*`），遵守项目 `.shellcheckrc`，支持 `[shellcheck].enable` 开启可选检查；**`.zsh` 跳过 ShellCheck** | **不接 ESLint / Biome**（如需运行请通过 `[[command]]`；`init` / `commands` 可自动探测复用项目已有 ESLint） |
| **自动修复 `vibe-engine fix`** | **支持**：`ruff check --fix --no-unsafe-fixes` | **支持**：`shellcheck -f diff \| git apply`（非 Git 用 `patch`） | **不支持**（均属非自动修复规则） |
| **类型检查** | **原生 `[mypy]`**（`mypy:*` 进基线、只拦新增、支持 `[[guidance]]`） | 无 | **原生 `[tsc]`**（`tsc:TS*` 按行进基线、只拦新增、支持 `[[guidance]]`） |
| **内置预设（`preset:*`）** | `preset:python-test-integrity` / `preset:test-integrity`（禁 `pytest.mark.skip`、`pytest.mark.xfail`） | 无内置预设 | `preset:js-test-integrity` / `preset:test-integrity`（禁 `it/test/describe` 的 `.skip` 与 `.only`）<br>`preset:js-debugging`（禁 `debugger`、空 `catch` 块和空 `.catch()` 回调）<br>`preset:js-explicit-any`（禁 TS `as any`） |
| **提交快照隔离注意事项** | 自动设 `PYTHONPATH` 指向快照；symlink 复用 `.venv`；Mypy 禁用持久缓存 | 保留执行权限；快照无 `.git` | symlink 复用 `node_modules`；Monorepo 工作区包有未暂存改动时打印警告；勿在 `commit` 跑 `npm ci` |

需要逐项看代码实例与详细原理，请跳转对应核心概念页：
- [规则体系（banned / boundary / guidance）](../concepts/rules.md)
- [屏蔽禁令、注释禁令与 Docstring](../concepts/comments-and-suppressions.md)
- [自动修复与通用 Linter](../concepts/autofix-and-linters.md)
- [类型检查与单元测试](../concepts/types-and-testing.md)
