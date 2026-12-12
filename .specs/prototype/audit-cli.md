# CLI 交互原型

沿用终端主题、字号和行高。每个字段单独一行，明细缩进两格。窄屏自然换行，长路径与命令不截断。错误带文字，深浅色均无需依赖颜色判断。JSON 字段、规则 ID 和外部工具输出保持原样。

界面语言使用 `--ui-lang en|zh`，优先于仓库偏好 `git config --local vibe-engine.language zh`，默认英文。统一将 ignore 的临时语言选项改为 --ui-lang，rule --lang 继续表示编程语言。

## 接入预览

```text
$ vibe-engine init --dry-run
Project  /work/app
Mode     First setup
Files
  engine.toml
  .gitignore
  .engine/baseline.json
  .githooks/pre-commit
  .github/workflows/vibe-engine.yml
Commands pending trial
  python -m pytest
Preview only. No changes made.

$ vibe-engine init --dry-run --ui-lang zh
项目  /work/app
模式  首次接入
文件
  engine.toml
  .gitignore
  .engine/baseline.json
  .githooks/pre-commit
  .github/workflows/vibe-engine.yml
待试跑命令
  python -m pytest
仅预览，未写入变更。
```

按实际配置列出目标，含 Agent 文件和 Git 配置。实际执行沿用同样的项目、模式和命令信息，先展示再写入。

| 状态 | English | 中文 |
|---|---|---|
| 克隆 | Activate local hooks | 激活本地钩子 |
| 已接入 | Reconfigure project | 重新配置项目 |
| 跳过 | No project commands will run. | 不执行仓库命令。 |
| 确认 | Apply these changes? [y/N] | 应用以上变更？[y/N] |
| 取消 | Cancelled. | 已取消。 |
| 无变更 | No changes needed. | 无需变更。 |
| 失败 | Cannot read engine.toml | 无法读取 engine.toml |

## 文件选择、修复和检查

```text
$ cd /work/app/src
$ vibe-engine fix --path a.py
Ambiguous path: a.py
  ./a.py
  /work/app/a.py

$ vibe-engine fix --path a.py --ui-lang zh
路径有歧义：a.py
  ./a.py
  /work/app/a.py

$ vibe-engine fix --path ./a.py --dry-run
ruff:F401
  /work/app/.venv/bin/python -m ruff check --fix --select F401 --force-exclude --no-unsafe-fixes --exit-zero -- src/a.py
```

预览从项目根目录执行的命令。ShellCheck 同时显示补丁应用方式。实际参数以当前工具、批次和配置为准。

| 状态 | English | 中文 |
|---|---|---|
| 空参数 | --rule cannot be blank. | --rule 不能为空。 |
| 越界 | Path outside project | 路径超出项目范围 |
| 无修复 | No safe fixes available. | 没有可以安全自动修复的违规。 |
| 快照回退 | Using local .engine/baseline.json. CI may differ. Stage the baseline to include it. | 本次使用本地 .engine/baseline.json，CI 结果可能不同。请暂存基线以纳入提交。 |
| 帮助 | --ui-lang {en,zh}  Interface language | --ui-lang {en,zh}  界面语言 |
