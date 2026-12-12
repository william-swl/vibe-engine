# `engine.toml` 配置参考

每个仓库根目录放一份 `engine.toml`。引擎对字段名执行严格校验——**字段拼错会直接报 `ConfigError`（退出码 2），不会被静默忽略。**

```mermaid
flowchart TD
    T["engine.toml"] --> A["顶层<br/>paths · exclude · source_roots<br/>languages · extends"]
    T --> B["[rules]<br/>循环依赖 · 注释 · docstring · 屏蔽"]
    T --> C["[ruff] · [mypy] · [shellcheck] · [docs]<br/>语言与文档检查器"]
    T --> D["[hook]<br/>收工钩子行为"]
    T --> E["[[banned]] · [[boundary]] · [[guidance]]<br/>自定义规则与指引"]
    T --> F["[[command]]<br/>动态命令与功能验证"]
    T --> G["[[frozen]] · [[loosened]]<br/>路径冻结与放宽留痕"]
```

## TOML 语法说明：单括号 `[table]` 与双括号 `[[array]]`

`engine.toml` 遵循标准 TOML 语法：

- **单括号 `[rules]`、`[ruff]`、`[mypy]`、`[hook]` 是普通表（Table / 键值对对象）**：全局唯一，里面放的是一组单例开关配置。
- **双括号 `[[command]]`、`[[banned]]`、`[[boundary]]`、`[[guidance]]`、`[[frozen]]`、`[[loosened]]` 是表数组（Array of Tables / 对象列表）**：因为一个仓库里可以有多条禁用规则、多个测试命令、多条放宽记录，每写一个双括号块就代表往列表里追加一个元素。

等价的 JSON 结构对照如下：

```toml
# TOML 写法
[rules]
no_suppression = true

[[command]]
name = "tests"
run = "pytest"

[[command]]
name = "typecheck"
run = "npm run typecheck"
```

```json
// 解析后的等价 JSON 结构
{
  "rules": { "no_suppression": true },
  "command": [
    { "name": "tests", "run": "pytest" },
    { "name": "typecheck", "run": "npm run typecheck" }
  ]
}
```

---

## 顶层字段

| 字段 | 含义 | 默认值 |
| --- | --- | --- |
| `paths` | 要检查的源码路径列表 | `["."]` |
| `exclude` | 排除的路径列表 | `[]` |
| `source_roots` | Python 包根目录，用来把文件路径换算成模块名 | `["src", "."]` |
| `languages` | 启用的语言：`python`、`shell`、`js`；不写则启用全部 | 全部 |
| `extends` | 共享规则来源，见 [共享规则](../guides/shared-rules.md) | `[]` |

## `[rules]`

| 字段 | 含义 | 省略字段时的默认值 |
| --- | --- | --- |
| `import_cycles` | `"on"` 启用 Python、JS/TS 仓内运行时循环依赖检查，`"off"` 关闭（`strict` 档为 `"on"`） | `"off"` |
| `comment_ban` | 禁止普通注释和 Python 裸字符串（豁免格式严格的工具指令，见 [屏蔽与注释](../concepts/comments-and-suppressions.md)） | `true`。`balanced` 模板显式写入 `false` |
| `comment_exclude` | 不检查注释禁令的路径（仅影响 `comment_ban`），如 `["tests", "docs"]` | `[]` |
| `docstrings` | `"allow"` 全部放行；`"public"` 仅放行公开接口；`"ban"` 全部禁止 | `"allow"` |
| `no_suppression` | 禁止 `noqa`、`type: ignore`、`pragma: no cover`、`@ts-ignore`、`eslint-disable`、`# shellcheck disable` 等就地屏蔽 | `true` |
| `allow_comment_patterns` | 额外允许的注释正则列表，如 `["Copyright"]` | `[]` |

## `[ruff]`

| 字段 | 含义 | 默认值 |
| --- | --- | --- |
| `enabled` | 是否运行 Ruff | `true` |
| `select` | 启用的类别；写 `"repo"` 则改用本仓自己的 Ruff 配置 | `["F", "E9", "B", "PLE"]` |
| `extend_select` | 在 `select` 之外追加的类别，如 `["SIM", "UP", "PT"]` | `[]` |

## `[mypy]`

| 字段 | 含义 | 默认值 |
| --- | --- | --- |
| `enabled` | 启用原生 Python 类型检查（诊断进基线、只拦新增） | `false` |
| `command` | 目标项目的 Mypy 启动命令，如 `".venv/bin/python -m mypy"`（支持引号分词，不执行 shell 语法） | 依次查找装有 Mypy 的 `.venv`、`venv`，再查 `PATH` 上的 `mypy` |
| `targets` | 传给 Mypy 的仓内 Python 目录或文件（归入基线的诊断仍须满足 `paths` 和 `exclude`） | `paths` |
| `gates` | 运行类型检查的关卡 | `["commit", "ci"]` |
| `timeout` | 单次 Mypy 进程最长运行秒数 | `300` |

## `[tsc]`

| 字段 | 含义 | 默认值 |
| --- | --- | --- |
| `enabled` | 启用原生 TypeScript 类型检查，需要启用 `js` 语言 | `false` |
| `command` | 编译器启动参数列表，例如 `["npx", "--no-install", "tsc"]` | 先找仓根的 `node_modules/.bin/tsc`，再找 PATH 中的 `tsc` |
| `project` | 传给 `tsc -p` 的仓内相对路径 | `"tsconfig.json"` |
| `gates` | 运行类型检查的关卡 | `["hook", "commit", "ci"]` |
| `timeout` | 单次编译器进程的最长秒数 | `60` |

编译器使用 `--noEmit --pretty false`，将增量缓存定向到运行后清除的临时目录。源码诊断用 `tsc:TS2322` 等规则名，基线按规则名、仓内路径和去掉首尾空白的源码行计数。收工检查将新增诊断限定在本轮改动文件，提交和 CI 检查完整项目。使用 `vibe-engine baseline --rule tsc:` 记录该检查器的存量，使用 `vibe-engine doctor` 核对编译器和基线版本。

## `[shellcheck]`

| 字段 | 含义 | 默认值 |
| --- | --- | --- |
| `enabled` | 是否运行 ShellCheck（`.zsh` 自动跳过） | `true` |
| `severity` | 最低严重度：`error`、`warning`、`info`、`style` | `"info"` |
| `enable` | 启用的 ShellCheck 可选检查列表（如 `["check-set-e-suppressed"]`）；可用名称见 `shellcheck --list-optional`，结果仍受 `severity` 限制 | `[]` |

## `[init]`

- `skip_commands` 保存交互中取消勾选的命令候选，例如 `skip_commands = ["pytest", "test"]`。`init` 和 `commands` 会跳过这些候选，`doctor` 也不会将其列为待接入。
- `commit_msg` 保存「通用约束」页的提交标题检查选项。设为 `true` 时，`init` 会接入 Git `commit-msg` 钩子，新克隆也可用 `init --yes` 沿用该设置。设为 `false` 时，`init` 会撤销自己安装且仍保持原样的钩子。未设置时，新项目默认不勾选。
- `agents` 保存要接入项目钩子和 Skill 的 Agent，例如 `agents = ["claude"]`。空列表表示跳过两个 Agent。省略时自动探测，命令行的 `--agents` 可覆盖本次安装范围。
- `generate_ci` 控制是否生成 GitHub Actions 模板，默认 `true`。设为 `false` 时沿用已有 CI，保留现有工作流。

## `[hook]`

| 字段 | 含义 | 默认值 |
| --- | --- | --- |
| `autofix` | 收工前先自动修掉本轮改动文件中可安全修复的违规再检查（默认关，原因见 [自动修复](../concepts/autofix-and-linters.md)） | `false` |
| `on_edit` | Claude Code 编辑后检查。`"hard"` 仅拦截硬规则，`"all"` 检查全部适用的单文件静态规则，`"off"` 关闭编辑后检查 | `"hard"` |
| `receipt` | 通过时的回执输出：`"changes"`、`"always"`、`"never"` | `"changes"` |

旧配置中的 `true` 等同于 `"hard"`，`false` 等同于 `"off"`。`"all"` 降为 `"hard"` 时，`[[loosened]]` 的 `what` 写 `hook.on_edit 放宽为 hard`。从 `"all"` 或 `"hard"` 降为 `"off"` 时，写 `hook.on_edit 关闭`。收工、提交和 CI 各按自己的关卡配置执行。

## `[git_workflow]`

```toml
[git_workflow]
mode = "local"
remote = "origin"
base = "main"
```

| 字段 | 默认值 | 含义 |
|---|---|---|
| `mode` | `off` | `local` 先验证并合入本地基准。`pr` 交付功能分支并通过 GitHub PR 合并。`off` 关闭工作流限制。 |
| `remote` | `origin` | 已配置的 Git 远程名。 |
| `base` | `main` | 基准分支名，如 `release/next`。 |
| `changed_checks` | `false` | `true` 时，本地提交和交付按改动选择 `commit` 命令。没有 `files` 的命令始终运行，改动 `engine.toml` 时运行全部 `commit` 命令。远端 `ci` 保持全量检查。 |

已启用工作流切换为 `off` 时须用 `[[loosened]]` 记录原因；在 `pr` 和 `local` 两种交付方式间切换不要求此记录。

首次启用时运行 `vibe-engine init` 接入当前克隆。已安装的钩子会读取最新模式。更改基准分支后，还需核对已有 GitHub Actions 的 push 触发分支。`init` 保留已有工作流。见 [Git 工作流命令](commands.md#git-工作流)。

## `[[dependency_root]]`

混合语言仓库可以按独立锁文件登记依赖根。例如 Python 服务和 pnpm 工作区分别安装：

```toml
[[dependency_root]]
path = "services/api"
manager = "uv"

[[dependency_root]]
path = "web"
manager = "pnpm"
```

显式列表替代自动发现，请列全需要准备的根。共享一份锁文件的 workspace 只登记工作区根。`manager` 支持 `uv`、`pnpm`、`pip`、`npm` 和 `script`。`args` 是参数数组；选择 `script` 时写完整的可执行程序及其参数。通过 `vibe-engine deps prepare` 可单独验证配置。

## `[development_plans]`

加入此表即可启用开发计划约定。各字段均可省略。「项目工作流」页可切换保存策略并调整目录。

```toml
[development_plans]
directory = "internal"
git_tracked = false
```

| 字段 | 默认值 | 含义 |
|---|---|---|
| `enabled` | `true` | `false` 停用计划约定，保留目录设置及已有忽略规则。 |
| `directory` | `"internal"` | 相对仓库根目录的路径，允许使用子目录。 |
| `git_tracked` | `false` | `false` 自动将目录加入根目录 `.gitignore`。`true` 允许开发计划进入版本管理。 |

Agent 在会话开始时收到约定，并根据内容判断要写的文件是否属于开发计划。保存计划时，第一行使用 `<!-- vibe-engine: development-plan -->`。Claude Code 的受支持写入工具会在落盘前拦截放错位置的带标记文件。收工钩子也会检查本轮 Git 可见的带标记文件。文件名可自由选择。识别依赖 Agent 加上标记，且钩子只检查它能观察到的文件。

停用已有约定（含移除配置表）或将私有计划改为允许跟踪，需要 `[[loosened]]` 说明原因。停用未留痕时，收工和 CI `guard` 仍按原约定检查本轮 Git 可见的计划；已记录的停用即时生效。变更目录不需留痕，检查采用新目录，不要求计划同时位于新旧两处。

运行 `vibe-engine init` 安装钩子并同步 Git 忽略设置。更改目录或切换到 `git_tracked = true` 后，再运行一次 `init` 同步忽略规则。更换目录时保留旧目录的忽略规则，以保护留在原处的计划。切换到 `true` 时只移除 Vibe Engine 为当前目录添加的规则。已有的用户规则会保留，冲突时会报告。将目录改为不跟踪时，需要先处理已经跟踪的文件及其历史。

## `[[banned]]`

禁用某种微观写法。必须恰好写五种形式之一（`api`、`command`、`import`、`call`、`pattern`），并与 `lang` 匹配，详见 [规则体系](../concepts/rules.md)。

| 字段 | 含义 |
| --- | --- |
| `api` / `command` / `import` / `call` / `pattern` | 被禁写法，五选一 |
| `names` | 配合 `import`，仅拦截这些具名导入（JS/TS） |
| `name` | 配合 `pattern`，规则名（必填） |
| `why` | **必填**：为什么禁 |
| `instead` | **必填**：改用什么（不能与 `why` 相同） |
| `paths` | 只在这些路径下生效 |
| `except_paths` | 这些路径除外 |
| `lang` | 作用语言，默认 `"python"` |
| `bad`、`good` | 供 `rules verify` 自证的正反样例 |
| `syntax` | JS/TS 的 `pattern` 规则可设 `"typescript"`，仅在 TypeScript 和 TSX 文件中匹配 |
| `example_extension` | 仅 `lang = "js"` 可用，默认 `".js"`；TypeScript 示例可设为 `".ts"` 或 `".tsx"` |

## `[[boundary]]`

禁止模块/目录间的违规依赖方向（支持 Python 和 JS/TS，不支持 Shell）。

| 字段 | 含义 |
| --- | --- |
| `source` | 受约束的模块或目录 |
| `forbidden` | 不得导入的模块、目录或包名列表 |
| `why`、`instead` | **必填** |
| `lang` | 默认 `"python"`，JS/TS 写 `"js"` |
| `bad`、`good` | 供 `rules verify` 自证的正反样例 |
| `example_extension` | 仅 `lang = "js"` 可用，默认 `".js"`；TypeScript 示例可设为 `".ts"` 或 `".tsx"` |

## `[[guidance]]`

给已有规则名或前缀（如 `ruff:BLE001`、`mypy:union-attr`、`shellcheck:SC2086`）外挂本仓推荐改法。

| 字段 | 含义 |
| --- | --- |
| `rule` | 规则名或前缀（多条匹配时取最长前缀） |
| `instead` | 本仓遇到该报错时的正确写法 |

## `[[command]]`

运行外部动态命令或测试，退出码非 0 即失败（不进基线，不需要 `why`/`instead`）。

| 字段 | 含义 | 默认值 |
| --- | --- | --- |
| `name` | 命令名称 | **必填** |
| `run` | 要执行的命令 | **必填** |
| `gates` | 在哪些关卡运行：`hook`、`commit`、`ci`。不带 `--gate` 的 `vibe-engine check` 执行所有配置的命令 | `["commit", "ci"]` |
| `timeout` | 超时秒数 | `120` |
| `files` | 影响 `hook` 的命令选择与 `verify` 的验证范围。启用 `git_workflow.changed_checks` 后也用于本地 `commit` 和交付关卡的命令选择。通配规则见 [功能验证](../guides/verification.md) | 无 |
| `feature` | 对应的功能名称（用于 `docs/feature-map.md` 核对） | 无 |
| `verify` | `true` 表示开启基于文件内容哈希的功能验证 | `false` |
| `defer_to_commit` | 配合 `verify = true` 与 `gates = ["commit", "ci"]`，把收工的验证要求交给提交关卡。同一 HEAD 与暂存树的成功记录可用于本地重试 | `false` |
| `pytest_batch` | 指向一个全量 pytest 命令的 `name` | 无 |
| `pytest_select` | 本地按 Python 导入关系选择测试。可显式关闭，或为透传 pytest 参数的脚本启用 | 标准 pytest 套件自动识别 |

`init` 和 `commands --apply` 新接入的 pytest 命令会写入 `pytest_select = true`。自动接入的命令试跑用时超过 5 秒时，默认只进入提交和 CI。未显式设置 `pytest_select` 的标准命令仍可自动识别，包括独立的 `pytest`、`python -m pytest`、`python3 -m pytest`，允许独立的 `-x`、`-q` 参数，且 `files` 为空或为 `["**/*.py"]`。自定义脚本可写 `pytest_select = true`，脚本须将参数传给同一次 pytest 调用并沿用项目根目录。自定义 `files` 继续控制该命令的触发范围。

收工和提交分别读取本轮改动和暂存快照，提交选测可独立于 Git 工作流启用。pytest 按项目自己的配置收集用例，再按改动文件和反向导入关系筛选。共享 fixture、删除的文件、无法定位到测试的改动、测试配置和依赖文件触发原套件。普通 Markdown/RST 变更跳过标准套件，在命令参数、PYTEST_ADDOPTS 或 pytest 配置中声明 doctest 的项目仍执行，显式匹配文档的命令也会执行。使用运行时注册、外部服务或自定义数据加载的项目，可以设置 `pytest_select = false` 保留原执行方式。CI、显式 `verify` 和 `verify = true` 的功能命令保持完整验证范围。

本仓的 `tests-fast` 显式设置 `pytest_select = true`，命令形如 `sh scripts/run-tests.sh tests/test_a.py tests/test_b.py`。这些具名测试作为本地回退范围。只改测试模块时，pytest 从实际收集的用例中运行改动文件和静态导入它们的测试。混合改动额外运行具名快检。此模式适用于测试模块之间的依赖可以通过静态导入追踪的项目。测试模块删除、导入图无法建立或改动影响共享 conftest 时，选测插件扩大到完整套件。仅改生产代码时，运行具名快检及可静态定位的关联测试。共享 conftest 存在动态依赖时，只追加名称对应且有导入关系的测试模块，如 `detect.py` 对应 `test_detect.py`。无法定位时运行具名快检。完整 CI 由独立的全量命令承担。

`pytest_batch` 的全量命令必须是无参数的 `sh scripts/run-tests.sh`，子命令只能追加一个或多个相对路径的 `test_*.py` 文件。测试脚本须将参数透传给 pytest。把全量命令和子命令放在一起。同一关卡命中的命令若被其他命令隔开，会独立执行，以保持命令顺序。

每个指定文件都必须收集到用例，且所有收集到的用例都必须完成并通过。结果缺失或未跑完会使关卡失败，并保留已有验证记录。共享结果显示子集的用例累计耗时，全量命令的墙钟时间已经包含这一段。如果子集用例耗时加上全量运行的额外开销超过子命令的预算，该子命令会按自己的超时独立执行。`vibe-engine verify <名称>` 始终直接执行指定命令。

明确设置 `pytest_batch` 且只在 `commit` 和 `ci` 运行的验证不阻塞 Stop Hook。其他关卡外的验证仍按原方式检查记录。可用 `vibe-engine check --format json` 查看静态检查、命令阶段和每条命令的计时。

## `[[frozen]]`

冻结仓内文件或目录，修改/删除/移动/新增均会被收工钩子和 CI `guard` 拦截。详见 [放宽与冻结](../guides/loosening-and-frozen.md)。

| 字段 | 含义 |
| --- | --- |
| `paths` | **必填**：冻结的文件或通配路径列表 |
| `why`、`instead` | **必填** |
| `until` | 可选：`YYYY-MM-DD`（有效至该日期在本地时区结束） |

## `[[loosened]]`

记录对规则/命令/基线的显式放宽，详见 [放宽与冻结](../guides/loosening-and-frozen.md)。

| 字段 | 含义 |
| --- | --- |
| `what` | 拦截报告中那一行的原文 |
| `why` | 放宽原因 |
| `date` | 日期字符串，格式为 `YYYY-MM-DD` |

## `[docs]`

可选的仓内 Markdown 链接检查，默认关闭。详见 [文档与代码同步](../guides/docs-sync.md)。

| 字段 | 默认值 | 含义 |
| --- | --- | --- |
| `enabled` | `false` | 启用 Markdown 链接检查 |
| `paths` | `["docs", "README.md"]` | 检查的文档路径（与顶层源码 `paths` 独立） |
| `exclude` | `[]` | 排除的文档路径 |
| `absolute` | `"resolve"` | `"resolve"` 只报告能找到仓内候选目标的 `/` 链接；`"ban"` 同时报告找不到候选的 `/` 链接 |
