# 类型检查、空值防御与单元测试约束

本页说明 `vibe-engine` 在静态类型检查、空值与类型转换防御方面的能力边界与推荐工程方案，以及对单元测试（以 `pytest` 和 JS 测试框架为例）的硬性约束与代码级指引。

---

## 一、类型检查与空值防御

### 1. 类型检查的接入方式与三语言差异

`vibe-engine` 默认不强制要求类型注解。按语言区分，**Python 支持原生 `[mypy]` 基线集成**，JS / TS 通过 `[[command]]` 运行类型检查器：

=== "Python（原生 `[mypy]` + 可选 Ruff `ANN`）"

    - **默认行为**：不强制写类型注解。
    - **开启原生 `[mypy]`**：在项目自己的 Python 环境装好 `mypy`，然后在 `engine.toml` 启用（或运行 `vibe-engine init --with-mypy`）：
      ```toml
      [mypy]
      enabled = true
      command = ".venv/bin/python -m mypy"
      targets = ["src"]
      gates = ["hook", "commit", "ci"]
      timeout = 300
      ```
    - **能做到什么**：
      - 每条诊断产出 `mypy:<错误代码>`（例如 `mypy:union-attr`、`mypy:arg-type`）；
      - **支持进基线、只拦新增**：运行 `vibe-engine baseline --rule mypy:` 把老代码的历史类型错误记进基线，之后只拦截新引入的类型错误；
      - **支持 `[[guidance]]`**：可为 `mypy:union-attr` 等错误码补充本仓推荐写法；
      - **首次自动绑定时的联动**：如果 `init` 首次生成配置时检测到项目已绑定 Mypy，会自动在 `[ruff].extend_select` 中加入 **`ANN001`**（函数参数注解）和 **`ANN201`**（公开函数返回值注解）。启用签名注解检查后，`init` 会提示如何按需豁免测试目录。在项目的 `pyproject.toml` 中可以这样配置 Ruff：

        ```toml
        [tool.ruff.lint.per-file-ignores]
        "tests/**" = ["ANN001", "ANN201"]
        ```

      - **升级 Mypy 后检查基线**：如果当前版本与基线记录不同，`vibe-engine doctor` 会显示两个版本并给出重录命令。先运行 `vibe-engine check --all`，核对新出现的诊断确属历史存量，再运行 `vibe-engine baseline --rule mypy:`。

=== "JS / TS（通过 `[[command]]` 跑 `tsc`）"

    - JS/TS 的 TypeScript 类型检查不内置在语言包里，而是通过 `[[command]]` 整体运行（`vibe-engine commands --apply` 会自动探测 `package.json` 里的 `typecheck` 脚本）：
      ```toml
      [[command]]
      name = "typecheck"
      run = "npm run typecheck"   # 例如 tsc --noEmit
      gates = ["commit", "ci"]
      timeout = 120
      ```
    - **与 Python `[mypy]` 的区别**：`[[command]]` 属于**整体通过或失败**（退出码 0 / 非 0），不能像 Python 的 `[mypy]` 那样按行进基线、只拦新增。
    - **禁止 `as any` 绕过类型检查**：可以在 `extends` 中加入内置预设 `preset:js-explicit-any`（或在 `vibe-engine init` 交互向导中勾选），按行拦截 TypeScript 中的 `$VALUE as any` 并支持存量基线。

=== "Shell"

    - Shell 是无类型脚本语言，无类型检查器；变量未定义、未加引号、数组误用等问题由 **ShellCheck**（`shellcheck:SC*`）覆盖并进基线。

### 2. 空值与类型转换防御：能力边界与替代 `assert` 的方案

`vibe-engine` 的 `[[banned]]` / `pattern` 基于语法树匹配，**不是数据流或符号执行引擎**，无法推导变量运行到某一行时是否可能为 `None`。

同时，不推荐在业务代码中依赖 `assert` 做空值或类型运行时兜底：
1. Python 在生产环境以 `-O` 参数启动时，解释器会**静默忽略所有 `assert` 语句**，使防线失效。
2. `assert` 抛出的 `AssertionError` 缺乏结构化业务语义，不利于上游捕获和排错。

**现代工程的推荐三层方案（配合 `vibe-engine` 落地）**：

```python
# 反例：裸 assert + 盲目访问可空属性
def get_user_domain(user: User | None) -> str:
    assert user is not None        # python -O 下会被静默跳过！
    return user.email.split("@")[1]

# 正例：类型缩窄 + 显式领域异常 + 入口层 Pydantic 校验
def get_user_domain(user: User | None) -> str:
    if user is None or user.email is None:
        raise ValueError("缺少有效的用户邮箱")
    return user.email.split("@")[1]
```

1. **静态推导层**：Python 开启 `[mypy]`（在 `pyproject.toml` 里打开 `strict_optional = true`、`check_untyped_defs = true`），JS/TS 开启 `tsconfig.json` 的 `"strictNullChecks": true`。未做非空缩窄就访问属性时，Mypy 会直接报 `mypy:union-attr`。
2. **系统边界校验层**：在 HTTP 请求、JSON/CSV 解析、数据库读取等外部输入边界，用 **Pydantic**（Python）或 **Zod**（JS/TS）把不可信数据转成强类型对象，尽量消除 `Any`。
3. **内部守卫层**：确实要在内部防御不可能状态时，用 `if ... is None: raise ValueError(...)` 替代裸 `assert`。你甚至可以在 `engine.toml` 里给 `mypy:union-attr` 配一条 `[[guidance]]` 强化这条约定。

---

## 二、单元测试的约束与编写指引

AI 写单元测试最常见的两大毛病是：**① 测试挂了就加 `skip`/`only` 作弊逃避；② 过度 Mock 内部实现，写出“重构就全挂、真出 bug 却全绿”的伪测试。**

`vibe-engine` 在**规则硬约束、代码级方法论指引、执行层隔离**三个层面管住测试质量：

### 1. 硬性规则层：封死所有测试逃避手段

在 `engine.toml` 中引入内置预设 `extends = ["preset:test-integrity"]`（或按语言分别引入 `preset:python-test-integrity`、`preset:js-test-integrity`），配合默认的 `no_suppression = true`：

=== "Python（pytest）"

    - **禁止 `@pytest.mark.skip`**：跳过测试等于删掉它，失败原因仍留在代码里。
    - **禁止 `@pytest.mark.xfail`**：标成预期失败后，代码真坏了也没人知道。
    - **禁止 `# pragma: no cover`**：不准靠行内注释刷高覆盖率。
    - **可选 Ruff `PT`（flake8-pytest-style）规范**：`vibe-engine init` 检测到 `pytest` 时会自动开启选定的 `PT` 规则，你也可以在 `[ruff].extend_select = ["PT"]` 中全面约束 fixture 括号风格、强制用 `pytest.raises`、禁止裸 `assert False` 等代码级写法。

    ```python
    # 违规：立刻被 preset:test-integrity 和 no_suppression 拦截
    @pytest.mark.skip(reason="先跳过")
    def test_checkout():
        ...

    def test_edge():  # pragma: no cover
        ...
    ```

=== "JS / TS（Jest / Vitest / Mocha）"

    - **禁止 `it.skip` / `test.skip` / `describe.skip`**：禁止静默跳过用例。
    - **禁止 `it.only` / `test.only` / `describe.only`**：防止 AI 为了让单条用例通过打上 `.only`，导致整套测试其余几百条用例静默不跑。
    - **禁止 `istanbul ignore` / `c8 ignore` / `v8 ignore`**：禁止逃避覆盖率检查。

    ```ts
    // 违规：立刻被 preset:test-integrity 拦截
    describe.only("OrderService", () => {
      it.skip("calculates discount", () => { ... });
    });
    ```

=== "Shell（bats / 自定义脚本）"

    - 通过 `[[command]]` 运行 `bats` 或测试脚本，退出码非 0 即阻断；
    - 可用 `[[banned]]` 的 `pattern` 禁止测试脚本里强行 `exit 0` 提前返回。

### 2. 代码级指引层：内置 Skill 对 `test_*.py` 写法的 4 条明确准则

`vibe-engine init` 安装的两个内置 Skill（`correction-to-rule` 和 `verify-feature`）直接面向 AI 给出了写单元测试的硬准则：

1. **断言“使用者可见的结果”，不断言内部实现**
   - 判断标准：*故意把外部行为改坏，测试必须失败；只重构内部实现，测试必须继续通过。*
   ```python
   # 反例：过度 Mock 内部私有方法，重构必挂、真 bug 漏测
   def test_export_bad(mocker):
       spy = mocker.spy(exporter, "_format_row")
       exporter.export([row])
       spy.assert_called_once()

   # 正例：走公共入口，断言外部可见输出与副作用
   def test_export_good(tmp_path):
       out = tmp_path / "report.csv"
       exporter.export([{"id": 1, "amount": 99}], out)
       assert out.read_text(encoding="utf-8") == "id,amount\n1,99\n"
   ```
2. **走真实调用路径，强制断言副作用**
   - 用户怎么调（CLI、公开函数、HTTP 接口），测试就怎么调；除了返回值，必须检查写出的文件、数据库记录、状态变更等真实副作用。
3. **先写能复现问题的失败测试（Red-Green）**
   - 修 Bug 时先写一个在当前代码上真实跑挂的测试，证明它真测到了痛点，再写修复代码让它变绿。
4. **测试环境隔离与“三不要”底线**
   - 文件/Git 操作类测试必须用 `tmp_path` 隔离（不污染真实仓库）；
   - 严禁为了通过检查而削弱断言、缩小输入范围、跳过副作用检查或伪造验证记录。

### 3. 执行与状态层：保证测试真跑、真隔离、不过期

- **先跑通再接入**：`vibe-engine commands --apply` 必须在本地真实执行且退出码为 `0` 才会把测试写入 `engine.toml`。
- **暂存区快照隔离**：`git commit` 时在独立临时快照里跑测试，杜绝“工作区改好了但没 `git add`，本地假装通过却提交了半成品”。
- **内容哈希绑定（`verify = true`）**：核心功能的验证命令一旦覆盖的源码被改了一个字节，旧凭证立即失效，AI 必须重跑并拿到新凭证才能收工。详见 [功能验证](../guides/verification.md)。
