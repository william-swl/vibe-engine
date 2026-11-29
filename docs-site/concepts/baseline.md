# 存量基线：只减不增

**老项目最怕一开严格规则就冒出几百条报错**——不仅人修不完，AI 也会被满屏存量噪音淹没。

`vibe-engine` 的做法是：**首次接入时把历史违规一次性记进 `.engine/baseline.json`；以后日常只拦基线之外的新增违规；历史存量修掉一处，基线自动收紧一处，绝不允许反弹。**

```mermaid
flowchart LR
    subgraph S1["1. 首次接入"]
        A["vibe-engine init --baseline"] --> B[(".engine/baseline.json<br/>（提交进 Git）")]
    end
    subgraph S2["2. 日常检查"]
        C{"命中违规<br/>在基线额度内？"} -->|是：历史存量| E["放行"]
        C -->|否：超出额度| F["拦截！"]
    end
    subgraph S3["3. 自动收紧"]
        G["修掉 1 处存量"] --> H["下次 check / hook stop<br/>自动原子重写 baseline.json"]
    end
    subgraph S4["4. CI 防膨胀"]
        I["vibe-engine guard --base origin/main"] --> J{"基线比主分支增长？"}
        J -->|无合法理由| K["CI 失败"]
        J -->|持平或下降| L["通过"]
    end
    S1 --> S2 --> S3 --> S4
```

## 一、基线记录方式（不绑定行号的内容指纹）

基线**不绑定行号**，而是按 **`(规则名, 相对路径, 该行去除首尾空白的代码文本) → 出现次数`** 记录内容指纹。

打开 `.engine/baseline.json`，你会看到类似结构：

```json
{
  "version": 1,
  "tools": {
    "vibe-engine": "0.1.0",
    "ruff": "0.17.6",
    "shellcheck": "0.11.0.1",
    "mypy": "2.4.1"
  },
  "entries": {
    "banned:time.sleep": {
      "src/pipe/run.py": {
        "time.sleep(5)": 1
      }
    },
    "mypy:union-attr": {
      "src/app/orders.py": {
        "return user.email.lower()": 1
      }
    },
    "shellcheck:SC2086": {
      "scripts/deploy.sh": {
        "cp $SRC $DST": 1
      }
    }
  }
}
```

- 在 `src/pipe/run.py` 顶部加了 20 行代码、`time.sleep(5)` 从第 10 行挪到第 30 行 → 指纹没变，**不会误报为新增**。
- 你在同一个文件里又新写了一行一模一样的 `time.sleep(5)` → 实测数量变成 `2`，超过基线额度 `1` → **多出来的 1 处会被立刻拦截**。
- 文件改名 → 只要内容指纹一致，条目会自动迁移到新路径。

## 二、哪些语言和检查能进基线？

| 检查类型 | Python | Shell | JS / TS | 说明 |
| --- | --- | --- | --- | --- |
| 引擎内置规则（`no_suppression` / `comment_ban` / `docstring-ban`） | 进基线 | 进基线 | 进基线 | 按代码行内容指纹 |
| 自定义 `[[banned]]` / `[[boundary]]` / `import_cycles` | 进基线 | 进基线（无 boundary/cycles） | 进基线 | 按代码行内容指纹 |
| 通用 Linter | `ruff:*` 进基线 | `shellcheck:SC*` 进基线 | — | 按代码行内容指纹 |
| 类型检查 | **`[mypy]` 的 `mypy:*` 进基线** | — | 通过 `[[command]]` 跑 `tsc`，**不进基线** | 只有声明在 `[mypy]` 中的 Python 类型错误支持按行进基线 |
| 文档链接 `[docs]` | 通用（Markdown 文件）进基线 | 通用 | 通用 | `docs:link` / `docs:absolute-link` |
| 动态命令 `[[command]]`（如 `pytest` / `vitest`） | **不进基线** | **不进基线** | **不进基线** | 命令型检查只看整体退出码 0 / 非 0 |

## 三、自动收紧的触发时机与实现方式

1. **触发时机**：本地运行 `vibe-engine check` 或 AI 收工触发 `vibe-engine hook stop`。提交关卡发现基线富余时会阻断，提示先在工作区收紧并暂存基线。
2. **实现方式**：引擎扫描当前所有违规后，把每个 `(规则, 文件, 行内容)` 的**实测数量**与 `.engine/baseline.json` 中的**存量额度**逐项对比。只要发现某项实测数量小于基线额度（甚至变成 `0`），引擎就会**自动原子重写 `.engine/baseline.json`**，把额度调低或删掉该条目。
3. **单向收敛**：把收紧后的 `.engine/baseline.json` 提交进 Git 后，以后哪怕有人把老问题代码又写回来，也会因为额度已清零而被判定为**新增违规**拦截。

!!! tip "未提交前撤回文件修改导致基线失配的处理方式"
    假设 AI 帮你修了 3 处存量，收工钩子自动把 `.engine/baseline.json` 扣减了 3 条；接着你觉得改动太大想拆成两个 Commit，用 `git restore src/a.py` 把其中一个文件改回去了。这时再跑 `check` 确实会报“新增违规”——因为 `baseline.json` 已经扣掉了。

    **解法极简**：`.engine/baseline.json` 本身就在 Git 跟踪里，直接同步回撤它即可：
    ```bash
    git restore .engine/baseline.json
    ```
    而且在 `git commit` 提交关卡里，只要你是部分暂存（工作区和暂存区不一致），引擎会进入快照模式，**快照模式明确规定不改写基线**，正是为了防止拆 Commit 时污染工作区基线。

## 四、为新增规则单独记录存量基线

新加了一条规则（例如刚禁用了 `requests.get`），旧代码里已经存在 12 处调用。**新规则命中的旧代码不会自动进基线**，会立刻算作新增。

正确的做法是用 `--rule` 只为这一条规则记存量，**千万不要用 `--reset`**：

```bash
# 正确：只把 banned:requests.get 这一条规则的存量加入基线
vibe-engine baseline --rule banned:requests.get

# 开启 [mypy] 时同理，只把 mypy 存量记进基线：
vibe-engine baseline --rule mypy:

# 危险：--reset 会重建整份基线，把你这轮不小心引入的其他新增违规也一起放过去！
# vibe-engine baseline --reset   # 尽量不要用，且 CI 的 guard 会拦截无理由增长
```

## 五、CI 里的 `guard`：防止基线被悄悄撑大

在 PR / 远端 CI 中运行：

```bash
vibe-engine guard --base origin/main
```

`guard` 会对比当前分支与 `origin/main` 的基线，**只有以下三种合法原因允许基线增长**，其他任何增长都会直接导致 CI 失败：

1. `engine.toml` 中新增了规则，或把已有规则调严了（例如开启了 `comment_ban`、`[mypy]` 或扩大了 `ruff` 规则集）。
2. `paths` 检查范围扩大到了新目录，或减少了 `exclude`。
3. 工具版本变更时，基线新记录的版本须与当前安装的版本一致。`extends` 共享文件的变更只允许该文件提供的规则增加存量。

!!! warning "同一个分支里“加规则 + 顺手塞新违规”的盲区"
    因为 `guard` 允许新加规则的存量进入基线，如果有人在**同一个 PR** 里既加了一条新规则、又顺手把新写出来的违规一起 `baseline --rule` 放进去了，`guard` 无法区分哪条是旧代码、哪条是这个 PR 新写的。
    **最佳实践**：把“新增规则 + 记录该规则存量”做成**单独一个小 PR** 先合并进主分支，之后的所有业务 PR 就会受到严格守卫。
