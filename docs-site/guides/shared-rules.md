# 共享规则与内置预设（`extends`）

同一套团队规范想在多个仓库里复用，不必每个仓复制粘贴：放进内置预设或共享 TOML 文件，在 `engine.toml` 顶层用 `extends` 引用即可。

```mermaid
flowchart LR
    P["内置预设<br/>preset:*"] --> E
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
| `preset:名字` | 随 `vibe-engine` 发布的只读内置清单 | 开箱即用，见下方内置预设一览 |
| 相对路径（如 `rules/shared.toml`） | 当前仓库内文件 | Monorepo 或随仓库分发的团队规范（**最推荐**，CI 可直接读取） |
| 绝对路径或 `~` 开头 | 仓库之外的本机文件 | 个人多仓试验；**CI 找不到文件时会直接失败**，`doctor` 会提醒 |

### 内置预设一览

`vibe-engine init` 的交互向导会按仓库语言自动推荐并写入对应预设，也可以手动加入 `extends`：

| 预设名 | 适用语言 | 包含规则 |
| --- | --- | --- |
| `preset:test-integrity` | Python、JS / TS | 合并版测试完整性预设，同时包含 `preset:python-test-integrity` 与 `preset:js-test-integrity` 的全部规则 |
| `preset:python-test-integrity` | Python | `banned:pytest.mark.skip`（禁止跳过测试）、`banned:pytest.mark.xfail`（禁止标为预期失败悄悄放行） |
| `preset:js-test-integrity` | JS / TS | `banned:it.skip` / `test.skip` / `describe.skip`（禁止跳过测试）、`banned:it.only` / `test.only` / `describe.only`（禁止 `.only` 导致其余用例不跑） |
| `preset:js-debugging` | JS / TS | `banned:debugger`（禁止遗留调试断点）、`banned:empty-catch-binding` 与 `banned:empty-catch`（禁止空 `catch` 吞掉异常） |
| `preset:js-explicit-any` | TypeScript | `banned:as-any`（禁止 `$VALUE as any`，仅在 `.ts` / `.tsx` 文件中匹配） |

*注：Shell 当前没有内置预设；如果 `extends` 中引用了本仓未启用语言的预设，对应规则会被静默跳过，不会报错。*

## 二、合并与覆盖规则

- 共享文件只提供 `[[banned]]`、`[[boundary]]`、`[[guidance]]`。
- `extends` 中多个来源声明同一作用范围的禁用或边界规则时，排在首位的来源优先。多个来源给同一 `rule` 配置 `[[guidance]]` 时也采用首份指引，以前的版本会采用末份。要沿用特定指引，可在本仓显式设置。
- 本仓里作用范围相同的规则，**会覆盖**继承来的同名规则；本仓的 `[[guidance]]` 也会覆盖同一 `rule` 的共享指引。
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
