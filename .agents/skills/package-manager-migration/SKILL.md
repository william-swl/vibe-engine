---
name: package-manager-migration
description: 评估、实施或复核 pip 到 uv、npm 到 pnpm 的项目迁移。用于切换包管理器、把 worktree 或 CI 的安装切到锁文件、审查迁移计划或检查迁移结果。日常安装、依赖升级、锁文件刷新和按现有配置准备 worktree 不需要此 skill。
---

# 迁移包管理器

迁移完成的标准是每个受影响的依赖根都能在干净环境中按提交的锁文件安装，项目原有的入口仍能运行。评估或复核请求先给出影响范围和证据，实施请求才写入项目。仓库已有开工流程时，按该流程进入任务 worktree。

## 盘点

- 找出依赖根、workspace 成员、清单、锁文件和现有 `[[dependency_root]]`。共享锁文件的 workspace 按根迁移。记录支持的 Python 或 Node 版本、包管理器版本、私有 registry 或索引及其凭据来源。保留平台条件、约束和本地依赖，凭据留在原有的安全注入渠道。
- 找到实际的安装和运行入口，包括 CI、Docker、部署、测试与构建脚本、开发文档和 worktree 初始化。逐个确认执行目录、依赖集合和命令。区分仓库内能一起更新的入口和需要在外部系统核实的入口。
- Python 要核对运行时依赖、开发与文档依赖、可选 extra、editable 安装和可执行脚本。`[project.optional-dependencies].dev` 是 extra，`uv sync --locked` 默认不会安装它。若保留 `.[dev]` 接口，在需要开发工具的入口传 `--extra dev`，包括通过 `[[dependency_root]].args` 配置 worktree。若增加 `[dependency-groups].dev`，先核对现有 `pip install .[dev]` 是否仍需支持。
- JavaScript 要核对 workspace 成员、跨包依赖、`packageManager`、peer dependencies、生命周期和原生构建脚本。pnpm 的依赖布局可能暴露原本靠 npm 提升而间接访问的包。补齐实际使用的直接依赖，按锁定的 pnpm 版本审查构建脚本授权。

## 预览并实施

在适用时复用 `vibe-engine deps migrate`。先运行对应方向的预览，用 `--root` 指向选定的依赖根。

```bash
vibe-engine deps migrate --root . --to uv
vibe-engine deps migrate --root frontend --to pnpm
```

1. 核对预览里的文件、待审查入口和限制。CLI 能自动更新的范围以预览为准。注意依赖根外的 CI、部署配置，以及复杂 Dockerfile 或仓库自定义脚本。目标锁文件已经存在时，也要核对各个入口实际使用的管理器。
2. 用可重复的 `--verify '命令'` 补上项目自己的验收。命令以依赖根为工作目录，CLI 直接执行命令和参数。若需要管道或多条命令，调用项目已有的脚本，或显式使用适当的 shell。`--verify` 参与指纹计算，预览和应用使用同一组参数。
3. 对同一条命令追加 `--apply --expect <预览指纹>`。迁移命令在隔离副本里生成锁文件、安装并验证，成功后才写回。源文件或参数变动时重新预览。若 CLI 报告不支持当前结构，在任务 worktree 参照现有入口和包管理器文档完成缺失部分，并执行同等验收。
4. 审查最终 diff，把仍指向旧管理器的相关入口与锁文件一并更新。确认所有根都能被自动发现，或由 `[[dependency_root]]` 完整指定。确认 `.venv/` 和 `node_modules/` 已忽略，以及新增 worktree 所用的基准将包含相应清单和锁文件。

## 验收与交付

- 在包含完整迁移改动、没有旧 `.venv` 或 `node_modules` 的隔离检出中验证。允许共享包下载缓存。跑实际的冻结安装入口，包括 `vibe-engine deps prepare`（受管工作树使用时）、`uv sync --locked` 或 `pnpm install --frozen-lockfile`，保留各入口所需的 extra、依赖组及其他参数。核对安装后锁文件没有变化。
- 跑受影响的测试、类型检查、构建和启动入口。涉及 CI、Docker 或不同平台时，尽量按原来的执行目录、运行时和参数验证。确保使用新环境中的工具，并检查开发、文档或生产场景各自所需的依赖是否齐全。
- 交付时列出改动的依赖根与入口、实际运行的命令及结果，以及本地无法验证的场景与原因。需要回退时，将清单、锁文件和调用入口作为同一组变更回退。
