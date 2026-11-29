# 旧仓落地与 `AGENTS.md` 瘦身

将 `vibe-engine` 接入已有代码和既有 `AGENTS.md` 的存量仓库时，核心工作围绕三件事展开：

1. **规则建设**：通过内置预设、历史挖掘与日常纠正逐步沉淀 `[[banned]]`、`[[boundary]]`、`[[guidance]]`，不必第一天全靠人工写全。
2. **AI 指引迁移**：将原有 `AGENTS.md` / `CLAUDE.md` 中可机械判定的条款迁入 `engine.toml`，由确定性钩子替代自然语言提醒。
3. **人机职责划分**：明确哪些初始化命令由工程师执行，哪些规则与验证命令可交由 AI 维护。

---

## 一、规则建设：预设起步 + 历史挖掘 + 持续固化

你完全不需要第一天就手写几十条规则。正确节奏分三步：

### 1. 先用内置预设与跨仓共享兜底
在 `engine.toml` 顶部加上内置预设，立刻封死最常见的 AI 测试作弊行为：

```toml
extends = ["preset:test-integrity"]
```

如果是多仓团队，还可以把通用规范放进共享文件（如 `extends = ["preset:test-integrity", "rules/shared.toml"]`），详见 [共享规则](guides/shared-rules.md)。

### 2. 让强 AI 基于内置 Skill 从仓库历史里主动挖规则
运行 `vibe-engine init` 后，仓库里已经自带了 **`correction-to-rule`** Skill（位于 `.claude/skills/correction-to-rule/` 和 `.agents/skills/correction-to-rule/`）。

你可以直接给强 AI（如 Claude / Codex）发一条指令，让它按内置 SOP 从四个真实数据源挖掘反模式（同一类错误出现 2 次即值得固化）：

- **Git 修复/回滚历史**：分析最近 50 次 `fix` / `revert` 提交，找出反复修同一类坑的地方；
- **统计与问题浏览器**：运行 `vibe-engine stats --attention` 和 `vibe-engine report`，定位反复被拦或存量最密集的区域；
- **代码里的“借口注释”**：搜索 `TODO`、`HACK`、“临时”以及解释“为什么这里绕着写”的注释；
- **PR 评审记录**：把评审里反复出现的“别这样写”提炼成规则。

AI 不会胡乱把所有东西都塞进 `engine.toml`，`correction-to-rule` Skill 规定了严格的**六层归宿决策树**（永远选最靠前的可行层）：

| 优先级 | 问题性质 | 正确归宿 | 执行方式 |
| --- | --- | --- | --- |
| 1 | 可以通过改 API 签名/数据结构让错写法写不出来 | **从设计上消除** | 改代码结构（最强） |
| 2 | 禁用的危险 API、命令、导入或语法模式 | **`[[banned]]`** | `vibe-engine rule ban …` |
| 3 | 模块/目录间的违规依赖方向 | **`[[boundary]]`** | `vibe-engine rule boundary …` |
| 4 | Ruff / ShellCheck / Mypy 已有对应规则 | **开启通用规则 + `[[guidance]]`** | 开规则 + `vibe-engine rule guide …` |
| 5 | 静态表达不了，但能通过运行脚本验证 | **`[[command]]`** | 写测试或检查脚本并接入 |
| 6 | 必须靠主观判断力、无法机械检查 | **`AGENTS.md`** | 写进文档，并明确告知人类此条无法机械拦截 |

### 3. 防 AI 编造规则：CLI 写规则自带“自证（Proof of Hit）”
Skill 要求 AI 必须通过 CLI（而不是手改 TOML）添加规则，并且带上 `--bad` 和 `--good` 样例：

```bash
vibe-engine rule ban time.sleep \
  --why "用 sleep 等状态变化会拖慢流程，还会掩盖竞态。" \
  --instead "调用 app.waiting.wait_until(条件, timeout)，例子见 tests/test_waiting.py。" \
  --bad $'import time\ntime.sleep(1)' \
  --good $'import time\ntime.time()' \
  --path src --except src/app/waiting.py
```

命令会在写入 `engine.toml` 之前，在临时沙箱里用同一套语言包实测：**`bad` 必须被命中、`good` 必须被放行**。如果 AI 拼错了 API 名或写了无效模式，CLI 直接拒绝写入，彻底防止“写了一条看似存在但永远不生效的假规则”。

### 4. 日常遇到一次纠正，当场固化一次
平时你只要在对话里纠正了 AI 一次（例如“以后别直接调 `requests.get`，走封装的 `http_client`”），紧接着说一句“把这条变成规则”，AI 就会触发 `correction-to-rule` 把它固化进 `engine.toml`。如果旧代码里已有存量，运行：

```bash
vibe-engine baseline --rule banned:requests.get
```

只把这条新规则的历史存量记入基线，之后任何新增都会被三道关卡拦住。

---

## 二、既有 `AGENTS.md` 与开发指引的调整方式

`vibe-engine` 的核心设计原则是将机械规范交给 `engine.toml` 与确定性钩子，让 `AGENTS.md` 仅保留需要理解的业务背景与架构上下文，不再依赖手动提示词反复提醒。

### 接入后的确定性通信机制
1. **开工自动注入（`hook session`）**：每次新开会话，Claude Code / Codex 自动运行 `vibe-engine hook session`，把当前仓库最高频的禁令、边界和验证要求压缩成一份 **2,000 字符以内**的精简摘要，直接注入模型上下文。`engine.toml` 更新后，下一次开工自动同步。
2. **收工按需打回（`hook stop`）**：即使 AI 没记住某条规则，收工时也会收到带 `why` 和 `instead` 的精准报错，当场改对即可。
3. **功能地图替代散乱的验证说明（`docs/feature-map.md`）**：核心功能怎么验、改了哪些文件要跑什么命令，统一登记在 `docs/feature-map.md` 和 `verify = true` 命令里，配合内置 `verify-feature` Skill 运作。

### 存量 `AGENTS.md` 一次性瘦身迁移（实操提示词）
如果你的仓库已经有一份又长又杂的 `AGENTS.md` / `CLAUDE.md`，只需要做**一次**结构化迁移——把下面这段话发给强 AI 即可：

> 请加载 `correction-to-rule` skill，阅读仓库现有的 `AGENTS.md`（和 `CLAUDE.md`）。
> 1. 找出其中可以被客观、机械判定的规范（例如禁止使用的库/函数、模块分层依赖、禁止跳过测试、代码风格/Linter 要求、必须运行的测试命令），按决策树逐条通过 `vibe-engine rule` 迁移到 `engine.toml` 中，每条都附带 `--bad` 和 `--good` 样例验证。
> 2. 如果新规则命中了历史存量，用 `vibe-engine baseline --rule <前缀>` 单独记入基线，不要用 `--reset`。
> 3. 从 `AGENTS.md` 中删掉已经成功迁移到 `engine.toml` 的条款，只保留必须由人/AI 主观理解的业务领域知识、架构背景和协作约定，并列出哪些条款无法机械化。

做完这一次迁移后，你的 `AGENTS.md` 会大幅瘦身，上下文窗口留给真正的业务思考，机械红线全部交由三道关卡守护。

---

## 三、人机职责边界：不要在 Skill 中让 AI 自动运行 `vibe-engine commands --apply`

`vibe-engine init` 与 `vibe-engine commands --apply` 属于仓库接入阶段的一次性人工配置动作，不应编排进给 AI 的日常 Skill：

| 动作 | 谁来执行 | 原因 |
| --- | --- | --- |
| `vibe-engine init --baseline` | **人类工程师** | 决定仓库的门禁档位、CI 接入和初始存量基线 |
| `vibe-engine commands --apply` | **人类工程师** | 决定哪些全仓测试套件绑定到 `commit` 和 `ci` 关卡；如果交给 AI，AI 在测试失败时可能自作主张重跑探测，试图覆盖或削弱 `[[command]]` 门禁 |
| `vibe-engine rule ban / boundary / guide` | **人类或 AI（经 `correction-to-rule`）** | 只能收严规则，且带自证检验；若试图放宽会被 `[[loosened]]` 审计拦截 |
| `vibe-engine verify <name> --add` | **人类或 AI（经 `verify-feature`）** | 为新开发的具体功能新增单点验证命令，先实测通过才写入，且不覆盖已有全仓测试 |

!!! warning "记住哪一步是概率的，哪一步是确定的"
    AI 是否主动加载 `correction-to-rule` 或 `verify-feature` Skill 取决于模型判断，是**概率性**的（你也可以自己直接敲 CLI 命令）；但规则和验证命令一旦写进 `engine.toml`，三道关卡的执行就是 **100% 确定性**的。
