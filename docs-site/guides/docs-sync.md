# 文档与代码同步

用 `[[command]]` 检查代码产生的接口描述、文档里的接口引用，以及可执行的文档示例。指南、架构说明和业务背景仍由作者维护。构建文档站时，可以让站点从接口描述生成参数表和示例。

## FastAPI 与 OpenAPI

在项目的开发环境中创建 `scripts/check_openapi.py`。把示例中的 `myapp.main` 改成应用的导入路径。导入应能在 CI 中完成，避免在导入时连接数据库或访问线上服务。

```python
import argparse
import difflib
import json
import re
from pathlib import Path

from myapp.main import app

parser = argparse.ArgumentParser()
parser.add_argument("--write", action="store_true")
args = parser.parse_args()

snapshot = Path("docs/openapi.json")
spec = app.openapi()
current = json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
if args.write:
    snapshot.write_text(current, encoding="utf-8")
    raise SystemExit(0)

previous = snapshot.read_text(encoding="utf-8") if snapshot.exists() else ""
if previous != current:
    print("".join(difflib.unified_diff(
        previous.splitlines(keepends=True), current.splitlines(keepends=True),
        fromfile=str(snapshot), tofile="当前 OpenAPI",
    )), end="")
    print("审阅接口变化后，运行 python -m scripts.check_openapi --write 更新快照。")

marker = re.compile(r"^<!-- api: (GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS|TRACE) (\S+) -->$")
missing = False
for page in sorted(Path("docs/api").rglob("*.md")):
    for line, text in enumerate(page.read_text(encoding="utf-8").splitlines(), 1):
        match = marker.fullmatch(text)
        if match:
            method, path = match.groups()
            if method.lower() not in spec.get("paths", {}).get(path, {}):
                print(f"{page}:{line} 引用了已不存在的接口 {method} {path}")
                missing = True

raise SystemExit(int(previous != current or missing))
```

在 `docs/api/` 的相应章节添加一行接口引用，例如 `<!-- api: POST /orders -->`。这条标记由上面的脚本验证。若文档站已有接口组件，可改为检查组件实际使用的 `path` 和 `method`，让渲染和验证共用引用。刷新快照后，失效的引用仍会报错。

从仓库根目录运行一次 `python -m scripts.check_openapi --write`，提交 `docs/openapi.json`，然后登记验证命令：

```toml
[[command]]
name = "api-docs-sync"
feature = "接口文档"
run = "python -m scripts.check_openapi"
files = ["myapp/**", "docs/api/**", "docs/openapi.json", "scripts/check_openapi.py", "pyproject.toml", "uv.lock"]
gates = ["hook", "commit", "ci"]
verify = true
```

`files` 要覆盖生成接口的代码、文档、快照、脚本和影响导出的依赖配置。开发时运行 `vibe-engine verify api-docs-sync`。收工关卡会在覆盖文件有改动时运行快速命令，提交关卡使用提交检查的文件快照，CI 每次都会重新验证。若命令依赖 Git 历史或构建环境，可将 `gates` 设为 `["ci"]`，收工仍会在相关文件变动时要求当前内容的验证记录。生成和验证分开运行，验证期间覆盖文件的内容发生变化会使验证失败。详见[功能验证](verification.md)。

## CLI 参考

把 `--help` 输出入库为 `docs/reference/cli-help.txt`，并由文档站从该文件渲染命令参考。项目有子命令时，给公开的子命令各保留一份帮助输出，或用项目自己的命令注册表生成完整参考。验证脚本可以这样写：

```python
import os
import subprocess
import sys
from pathlib import Path

current = subprocess.check_output(
    [sys.executable, "-m", "mytool", "--help"],
    text=True,
    env={**os.environ, "COLUMNS": "88", "NO_COLOR": "1"},
)
snapshot = Path("docs/reference/cli-help.txt")
if "--write" in sys.argv[1:]:
    snapshot.write_text(current, encoding="utf-8")
elif not snapshot.exists() or snapshot.read_text(encoding="utf-8") != current:
    print("命令帮助已变化。审阅后用 --write 更新 docs/reference/cli-help.txt。")
    raise SystemExit(1)
```

可把脚本保存为 `scripts/check_cli_docs.py`，用与 OpenAPI 示例相同的 `[[command]]` 方式登记 `python -m scripts.check_cli_docs`。使用固定的 Python 和依赖版本，避免运行环境变化造成无关的差异。手写的用法如果需要机器验证，可把示例做成测试，再把结果纳入关卡。

## Markdown 链接检查

`[docs]` 可以单独启用。它检查仓内目标是否存在，在收工时也能报告由目标删除或改名引起的相对链接断裂，即使这一轮没有编辑文档。详见 [engine.toml 参考](../reference/engine-toml.md#docs)。

```toml
[docs]
enabled = true
paths = ["docs", "README.md"]
```

已有问题可用 `vibe-engine baseline --rule docs:` 纳入基线。可确定目标的新增根路径链接会给出相对链接建议，可先预览再运行修复：

```bash
vibe-engine fix --rule docs:absolute-link --dry-run
```
