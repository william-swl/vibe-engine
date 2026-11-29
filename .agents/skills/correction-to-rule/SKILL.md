---
name: correction-to-rule
description: 把一次对 agent 的纠正变成可强制执行的检查，或主动找出 agent 反复犯的错并逐类消除。用户纠正了写法、code review 里发现重复出现的反模式、用户说“以后别再这样写”“把这条变成规则”、收工检查里同一条规则反复被拦时使用。不用于一次性的需求变更。
---

# 把纠正变成规则

一次纠正只在当前对话里有效；写成检查后，对以后所有改动都有效。按下面的顺序选最靠前的可行做法，不要直接往 AGENTS.md 里加一句话。

## 0. 主动找出反复出现的错误（没人纠正时也可以做）

读这些，把错误按类归并，同一类出现两次才算一类：

- `vibe-engine stats --attention`：被放行过的规则、在多个会话里反复被拦的规则。
- 最近的回滚和修复提交（`git log --grep='^fix\|^revert' -n 50`）、评审意见、解释“为什么绕路”的注释。
- `vibe-engine rules`：哪些规则被拦得最多，哪些没有 bad 示例。

## 1. 判断该落在哪一层

1. **从设计上消除**：能不能改 API 或结构，让错误写法根本写不出来？能就先做这个。
2. **用类型约束合法写法**：固定取值用 `Literal` 或 `Enum`，固定字典结构用 `TypedDict` 或数据类，只依赖部分行为的接口用 `Protocol`。外部输入先做运行时校验，再转成有类型的数据。启用 `[mypy]` 让类型约束在关卡里生效。
3. **禁用某个 API 或模块**：用 `vibe-engine rule ban`。
4. **依赖方向不对**（某层不该导入另一层）：用 `vibe-engine rule boundary`。
5. **通用 lint 已有对应规则**：在 `engine.toml` 的 `[ruff].extend_select` 里启用，再用 `vibe-engine rule guide` 补上本仓的正确做法。
6. **以上都表达不了，但行为能观察**：写一个会失败的行为测试或检查脚本，在 `engine.toml` 里登记为 `[[command]]`。测试断言使用者看得到的结果，不断言内部实现：故意改坏行为它要失败，只改内部实现它要继续通过。
7. **确实需要判断力、无法机械检查**：才写进 AGENTS.md，并告诉用户这条无法强制执行。

## 2. 写规则

每条规则都要回答三个问题，缺一个命令就不接受或不算证明过：

- `--why`：这种写法造成什么问题。
- `--instead`：正确做法是什么、去哪里找。写具体的函数、模块或文档路径，不要写“不要这样做”。写了路径，`vibe-engine doctor` 会核对它存在。
- `--bad`：一段应当被这条规则拦住的代码，取自真实出过的错。`--good` 是不该被拦的相近写法。`vibe-engine rules verify` 会用它们检查规则还能不能命中，CI 里也会运行。

```bash
vibe-engine rule ban time.sleep \
  --why "用 sleep 等状态变化会拖慢流程，还会掩盖竞态。" \
  --instead "调用 app.waiting.wait_until(条件, timeout)，例子见 tests/test_waiting.py。" \
  --bad $'import time\ntime.sleep(1)' \
  --good $'import time\ntime.time()' \
  --path src --except src/app/waiting.py

vibe-engine rule boundary app.ui --forbid app.db \
  --why "界面层直接查库会让表结构变更波及所有页面。" \
  --instead "通过 app.services 里的函数取数据，缺的就在那里加。" \
  --bad "from app.db import session" --good "from app.services import load"

vibe-engine rule guide ruff:BLE001 \
  --instead "捕获具体异常；确实要兜底时只在入口处用 app.errors.report()。"
```

Shell 和 JS/TS 的写法（用 `--lang` 指定语言，目标只能选一种）：

```bash
vibe-engine rule ban --lang shell --command eval \
  --why "eval 会把字符串当命令执行，引号一错就是注入。" \
  --instead "用数组构造命令，例子见 scripts/lib/run.sh。" \
  --bad 'eval "$cmd"'

vibe-engine rule ban --lang js --import react --names useEffect \
  --why "useEffect 把数据流藏在渲染之后，agent 容易写出多余的同步。" \
  --instead "用派生状态或事件处理函数，例子见 src/hooks/use-selection.ts。" \
  --bad "import { useEffect } from 'react'"

vibe-engine rule ban --lang js --call setTimeout \
  --why "裸定时器会泄漏且难以测试。" \
  --instead "用 src/lib/scheduler.ts 里的 schedule()。" \
  --bad "setTimeout(() => work(), 100)"

vibe-engine rule boundary packages/ui --lang js --forbid apps/app \
  --why "共享 UI 依赖应用代码会让它无法独立发布。" \
  --instead "把共用的部分移进 packages/ui 或 packages/types。"
```

写不成上面几种的特殊写法，用 `--pattern '<ast-grep 模式>' --name <规则名>`（Python、Shell、JS/TS 都支持）。

`--path` 限定生效范围，`--except` 留出唯一允许使用的地方（例如封装它的那个模块）。

不带 `--bad` 时，命令会告诉你这条规则现在命中几处；命中 0 处又没有 `--bad`，说明它还没有被证明能命中，补上 `--bad` 再运行 `vibe-engine rules verify`。

## 3. 处理存量

运行 `vibe-engine check`，看新规则命中了多少处已有代码；存量很多时运行 `vibe-engine report`，在生成的 `.engine/report.html` 里按规则和目录看分布，再决定先清哪里。

- 数量少：直接改掉。
- 数量多：运行 `vibe-engine baseline --rule <规则名>`（例如 `banned:time.sleep`）把存量记入基线，之后只拦新增。把存量数量告诉用户。
- 不要用 `vibe-engine baseline --reset`，那会把所有规则的新增违规一起放过。

## 4. 汇报

对每一类错误，告诉用户：

- 证据：它出现在哪几处（提交、评审意见、被拦记录）。
- 选了哪一层，以及为什么更高的层不行。
- 加了哪条规则、生效范围、存量多少处、怎么处理的、`--bad` 示例是什么。

如果这条规则对用户的所有仓都适用，说出来，由用户决定是否放进共享规则。被拦的规则如果其实是误拦，运行 `vibe-engine feedback <规则> --false-positive --note '…'` 记下来。

## 不要做

- 不要用注释、docstring 或裸字符串提醒后来者，也不要加 `noqa`、`type: ignore`、`@ts-ignore`、`eslint-disable`、`# shellcheck disable`。
- 被注释禁令拦下时，不要只删掉注释而保留它所辩解的做法：先把那个做法改对。
- 不要为了让检查通过而删规则、放宽范围或扩大 `exclude`。确实需要时先问用户；用户同意后在 `engine.toml` 末尾加一条 `[[loosened]]`（`what` 写收工报告里那一行原文，`why` 写理由，`date` 写今天的日期）。没有这条记录，收工检查和 CI 都会拦。
