# 功能验证（`verify = true` 与内容哈希证据）

静态检查只能证明代码“没有已知的坏写法”，**不能证明功能真的还能跑通**。

在 AI 辅助开发里，最常见的一类翻车是：AI 改完了一个核心模块，看着代码逻辑没问题，就自信地总结“Bug 已修复，逻辑已闭环”，其实压根没跑过端到端验证。

`vibe-engine` 默认在收工时要求针对当前文件内容的验证记录。可以将独立命令或 pytest 子集交给提交和 CI 执行。CI 每次实际运行所有功能命令。

---

## 一、端到端示例：内容哈希如何阻断未验证的修改

### 1. 在 `engine.toml` 里登记一条带 `verify = true` 的命令

=== "Python"

    ```toml
    [[command]]
    name = "export-report"
    feature = "报告导出"
    run = "python scripts/export.py data/sample.csv --check"
    files = ["scripts/export.py", "src/app/report/**"]
    gates = ["commit", "ci"]
    verify = true
    ```

=== "Shell"

    ```toml
    [[command]]
    name = "release-dry-run"
    feature = "发布脚本预演"
    run = "bash scripts/release.sh --dry-run"
    files = ["scripts/release.sh", "scripts/lib/**"]
    gates = ["commit", "ci"]
    verify = true
    ```

=== "JS / TS"

    ```toml
    [[command]]
    name = "checkout-e2e"
    feature = "下单结算流程"
    run = "npx vitest run tests/checkout.spec.ts"
    files = ["src/checkout/**", "tests/checkout.spec.ts"]
    gates = ["commit", "ci"]
    verify = true
    ```

也可以直接用 CLI 新增（引擎会**先实测跑通一次**才写入 `engine.toml`；用时超过 30 秒的不会放进 `hook` 关卡）：

```bash
vibe-engine verify export-report --add \
  --run "python scripts/export.py data/sample.csv --check" \
  --files "scripts/export.py" --files "src/app/report/**" \
  --feature "报告导出"
```

`--files` 的所有模式合起来必须至少匹配一个实际文件。若全部未匹配，`--add` 会列出模式并退出，不试跑命令，也不写配置或验证记录。单个模式可以暂时没有匹配。已有验证如果失去最后一个覆盖文件，即使命令退出码为 0，也不会获得有效记录；请更新路径或移除不再需要的验证。

### 2. 收工前查询待验证命令

```bash
vibe-engine verify --needed
vibe-engine verify --needed --path src/app/report/builder.py --verbose
```

`--needed` 列出当前 Git 改动中命中 `files` 且缺少有效记录的 `verify = true` 命令，包括暂存、未暂存、未跟踪和删除的文件。非 Git 仓库默认查询全部验证命令。也可以用一个或多个 `--path` 指定文件来代替 Git 改动列表；相对路径以仓库根目录为准。

查询只显示状态。需要补验的命令会给出 `vibe-engine verify 名字`，设置 `defer_to_commit` 的命令会提示由提交自动验证。加 `--verbose` 还会显示命中且记录有效的命令。

### 3. 实际拦截流程演示

1. AI 修改了 `src/app/report/builder.py`，准备直接结单收工。
2. 触发收工钩子 `vibe-engine hook stop`。钩子发现 `src/app/report/builder.py` 命中了 `export-report` 的 `files` 范围。
3. 钩子去检查 `.engine/evidence/export-report-<hash>.json`，并对当前 `files` 覆盖的全部文件重新做流式内容哈希。
4. 因为 `builder.py` 改了内容，**当前哈希与旧记录不匹配**（哪怕只改了一个字节、删了文件或改了名都会失效）。
5. 收工钩子立即以**退出码 2 阻断**，打回给 AI：
   ```text
   修改了受保护功能“报告导出”，但缺少针对当前内容的验证记录。
   请运行：vibe-engine verify export-report
   ```
6. AI 被迫在终端真实执行 `vibe-engine verify export-report`：
   - **运行前**：对覆盖文件算一次内容哈希 $H_1$；
   - **执行命令**：真实跑 `python scripts/export.py data/sample.csv --check`；
     - 如果有隐藏崩溃（退出码非 0），旧凭证立刻作废，**不会写入新凭证**，AI 必须修代码；
   - **运行后**：再对覆盖文件算一次内容哈希 $H_2$；
     - 如果命令自己在运行过程中修改了覆盖文件（$H_1 \neq H_2$），本次验证不算数，不写凭证；
   - 只有退出码为 `0` 且 $H_1 = H_2$，引擎才把新哈希、HEAD 和末尾输出写入 `.engine/evidence/`，AI 才能顺利收工。
7. 即使有人在本地手工伪造了 `.engine/evidence/*.json`，**远端 CI 关卡对所有 `verify = true` 的命令一律强制真跑**，假凭证在 CI 必现原形。

---

## 二、各关卡怎么处理 `verify = true`

```mermaid
flowchart TD
    A["本轮改动命中了 files 范围"] --> B{"gates 是否包含 hook？"}
    B -->|"是（快命令，≤30s）"| C["收工钩子直接运行命令<br/>通过后顺手写入验证记录"]
    C --> OK["放行"]
    B -->|"否，且明确交由提交与 CI"| OK
    B -->|"否，其他命令"| D{"本地已有匹配当前内容<br/>哈希的有效记录？"}
    D -->|有| OK
    D -->|没有或已过期| X["退出码 2 拦截：<br/>要求运行 vibe-engine verify 名字"]
    CI["远端 CI 关卡"] --> R["无视 gates 和本地记录<br/>所有 verify = true 命令强制真跑"]
```

### 验证记录的有效性规则
- **认内容，不认时间戳**：对覆盖文件的完整内容做哈希，改一个字节立即失效。
- **删除和改名也算改动**：同样需要重新验证。
- **超时与明确失败的区分**：命令明确返回非 0 退出码时，针对同一内容的旧记录作废；超时不作废旧记录。
- **提交关卡快照写回**：提交关卡在快照模式下通过的验证记录会写回真实仓库，但它记录的是**暂存区的内容哈希**；如果工作区内容不同，回到收工关卡仍会提示过期。

### 交给 Git 提交关卡

给确定性的本地检查设置 `defer_to_commit = true`、`verify = true` 与 `gates = ["commit", "ci"]`。收工直接交给提交处理。普通 `git commit` 触发提交关卡，所选命令在暂存快照中执行并生成验证记录。

重试时，本地提交关卡可以复用同一 HEAD、整棵暂存树、命令文本及覆盖文件哈希的成功记录。暂存区再发生变化时会重新运行。手动 `verify` 仍验证工作区；缺少快照的提交检查、交付检查与 CI 每次正常执行。适合选择可独立重复运行、由仓库文件决定结果的命令。回归测试位于 `tests/test_verify_layer.py`。

### `files` 通配规则

| 写法 | 匹配含义 |
| --- | --- |
| `*` | 可跨目录：`src/*` 匹配 `src/a/b.py` |
| `**/` | 匹配零层或多层目录：`src/**/a.py` 同时匹配 `src/a.py` 和 `src/x/y/a.py` |
| `?` | 匹配任意单个字符 |

---

## 三、配合功能地图（`docs/feature-map.md`）

`vibe-engine init` 会在仓库里生成 `docs/feature-map.md`，按功能分节写明“入口”和“验证命令”。`vibe-engine doctor` 会自动核对三件事：

1. 功能地图里写的验证命令在 `engine.toml` 里是否存在；
2. 每条 `verify = true` 的命令是否在功能地图里有对应章节；
3. 功能地图里写的入口文件是否真实存在。

你还可以把同样的 `verify = true` 机制用来做 OpenAPI / CLI 文档快照同步，见 [文档与代码同步](docs-sync.md)。
