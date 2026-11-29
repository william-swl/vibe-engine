# 共享规则与内置预设（`extends`）

同一套团队规范想在多个仓库里复用，不必每个仓复制粘贴：放进内置预设或共享 TOML 文件，在 `engine.toml` 顶层用 `extends` 引用即可。

```mermaid
flowchart LR
    P["内置预设<br/>preset:test-integrity"] --> E
    S["仓内共享文件<br/>rules/shared.toml"] --> E
    X["仓外共享文件<br/>~/team-rules.toml"] --> E
    E["engine.toml<br/>extends = [...]"] --> R["合并后的规则集<br/>banned / boundary / guidance"]
    L["本仓自定义规则"] -->|"作用范围相同时<br/>本仓覆盖共享"| R
```

## 一、快速使用

```toml
extends = ["preset:test-integrity", "rules/shared.toml"]
```

| 写法 | 来源 | 适用场景 |
| --- | --- | --- |
| `preset:名字` | 随 `vibe-engine` 发布的只读内置清单 | 开箱即用（目前内置 `preset:test-integrity`） |
| 相对路径（如 `rules/shared.toml`） | 当前仓库内文件 | Monorepo 或随仓库分发的团队规范（**最推荐**，CI 可直接读取） |
| 绝对路径或 `~` 开头 | 仓库之外的本机文件 | 个人多仓试验；**CI 找不到文件时会直接失败**，`doctor` 会提醒 |

### 内置预设 `preset:test-integrity` 的规则范围

=== "Python"

    - `banned:pytest.mark.skip`：禁止跳过测试
    - `banned:pytest.mark.xfail`：禁止标为预期失败悄悄放行

=== "JS / TS"

    - `banned:it.skip` / `banned:test.skip` / `banned:describe.skip`：禁止跳过用例或测试组
    - `banned:it.only` / `banned:test.only` / `banned:describe.only`：禁止 `.only` 导致其余用例静默不跑

=== "Shell"

    - 当前内置预设不含 Shell 规则；Shell 仓库可在 `extends` 中直接引用，对应未启用的语言规则会被静默跳过，不会报错。

## 二、合并与覆盖规则

- 共享文件只提供 `[[banned]]`、`[[boundary]]`、`[[guidance]]`。
- 本仓里作用范围相同的规则，**会覆盖**继承来的同名规则（方便个别仓库微调 `instead` 指引）。
- 如果本仓 `languages` 没启用某种语言，共享文件里属于该语言的规则会被自动跳过。
- 共享文件的内容摘要会记入 `.engine/baseline.json` 的 `tools` 字段；团队更新共享规则导致的新存量，CI `guard` 会按“工具升级”合法放行。

## 三、通过 CLI 往共享文件里加规则

```bash
vibe-engine rule ban time.sleep \
  --why "用 sleep 等状态会拖慢测试并掩盖竞态。" \
  --instead "改用 wait_until 轮询。" \
  --bad $'import time\ntime.sleep(1)' \
  --good $'import time\ntime.time()' \
  --shared rules/shared.toml
```

命令会先运行沙箱自证，校验通过后写入 `rules/shared.toml`，并自动把该文件加入本仓 `engine.toml` 的 `extends`。校验失败时两边文件都不会被修改。
