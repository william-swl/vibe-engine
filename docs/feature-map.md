# 功能地图

vibe-engine 的使用者是装了它的仓库和在里面工作的 agent。每个功能一节。改了某个功能相关的文件，收工前运行对应功能的验证（`vibe-engine verify <命令名>`）。

验证脚本是 `scripts/verify-engine.sh`。它在临时目录里建一个小仓，走和真实使用相同的命令，所以不会碰本仓的文件。

## 检查和基线

- test_baseline_notice_only_on_local_fallback 核对本地基线回退提示，覆盖提交时的文本和 JSON。若需要 CI 使用同一基线，运行 `git add .engine/baseline.json`。
- `baseline --rule` 和 `fix --rule` 拒绝空白前缀，避免环境变量为空时扩大修改范围。对应 test_blank_rule_preserves_sources_and_baseline。提交快照优先使用暂存基线，缺失时记录本地基线来源，见 test_snapshot_records_local_baseline_source。
- 功能：对仓库跑全部检查，只拦基线之外的新增违规；`rule ban` 把一次纠正写成规则，规则带 `--bad` 示例证明它能命中。
- 默认最多显示 60 条新增违规；`--no-limit` 只取消上限、仍只列新增，`--all` 才连同基线存量一起列出。对应 test_check_no_limit_lists_every_new_finding_without_baseline 和 test_check_all_includes_baseline_entries_while_no_limit_does_not。
- 使用者怎么到达：`vibe-engine check`、`vibe-engine rule ban`、`vibe-engine rules verify`。
- 入口：`src/vibe_engine/cli.py`
- 前置条件：仓库里有 `engine.toml`。
- 怎么运行：`sh scripts/verify-engine.sh check`
- 验证命令：`check-flow`
- 什么结果算通过：新仓里 `check` 先通过；写入一个违规后 `check` 失败，输出里有 `banned:time.sleep` 和“改用”的做法；`rules verify` 通过。
- 证据：命令输出和 `.engine/evidence/check-flow-2b2e5a04.json`。
- 已知的坑：验证脚本用 PATH 里的 `vibe-engine`，用别的安装位置时设置 `VIBE_ENGINE`。

## pytest 验证去重

- 入口：`[[command]].pytest_batch` 和 `vibe-engine check --gate commit` / `--gate ci`。
- 验证命令：`pytest-batch-flow`。
- 什么结果算通过：全量命令和功能子集同时命中时只启动一次 pytest；功能验证记录由该次运行的实际结果生成，缺失、失败、超时或内容变化不写成功记录；单独 `vibe-engine verify` 仍会运行指定测试。
- 证据：命令输出及 `.engine/evidence/` 内名为 `pytest-batch-flow` 的验证记录。
- 并行运行：pytest 使用 xdist（`-n auto`）时，只有主进程写报告，用各 worker 收集到的用例列表，不再写出空报告。对应 test_report_covers_every_case_when_pytest_runs_in_parallel。

## 收工钩子

- 子模块指纹覆盖 HEAD、Git 状态和已变更文件内容。test_dirty_submodule_reedit_blocks_stop 验证已有修改再次等长编辑会触发 Stop，也覆盖未跟踪文件和删除。临时仓库中一个子模块、一个 6 字节的修改文件，连续 7 次 touch.dirty 的本机中位耗时为 42.6 ms，仅供参考。
- 功能：agent 每轮结束时按改动选择快检，拦住新增违规、未记录的规则放宽和缺少收工验证记录的功能改动。配置为交由提交和 CI 验证的功能由 Git 提交关卡自动执行。冻结路径、规则与基线保护仍在收工时检查。本仓在提交时运行 `tests-fast`，按改动选测。只改 pytest 测试模块时运行该文件及静态依赖它的测试。只改 README 正文时跳过 pytest，仍检查文档链接。
- 使用者怎么到达：agent 结束一轮时由 Claude Code 或 Codex 自动运行 `vibe-engine hook stop`。
- 入口：`src/vibe_engine/hook.py`
- 前置条件：仓库有 `engine.toml` 和基线。
- 怎么运行：`sh scripts/verify-engine.sh hook`
- 验证命令：`hook-stop`
- 什么结果算通过：本轮新增违规时钩子以退出码 2 拦截并在 stderr 说明规则；去掉违规后放行。
- 证据：命令输出和 `.engine/evidence/hook-stop-c0fdd6f2.json`。
- 已知的坑：这条验证模拟了钩子的输入，没有经过真实的 Claude Code 或 Codex 会话；换了 agent 版本后用 `VIBE_ENGINE_HOOK_LOG` 抓一次真实载荷核对。

## 基线守卫

- 功能：CI 里对比基准分支，拦基线增长和没有记录的规则放宽。
- 使用者怎么到达：`vibe-engine guard --base origin/main`。
- 入口：`src/vibe_engine/guard.py`
- 前置条件：完整 git 历史。
- 怎么运行：`sh scripts/verify-engine.sh guard`
- 验证命令：`guard-flow`
- 什么结果算通过：关掉 `no_suppression` 的提交没有 `[[loosened]]` 记录时 `guard` 失败，输出里有“rules.no_suppression 关闭”。
- 证据：命令输出和 `.engine/evidence/guard-flow-4d319ba9.json`。
- 已知的坑：只验证了放宽被拦，加记录后放行的路径由单元测试覆盖。

## 问题浏览器

- 功能：生成只读的静态网页，包含总览、违规问题、功能验证、环境诊断与本机拦截统计。
- 使用者怎么到达：`vibe-engine report`。
- 入口：`src/vibe_engine/webreport.py`
- 前置条件：仓库有 `engine.toml`。
- 怎么运行：`sh scripts/verify-engine.sh report`
- 验证命令：`report-flow`
- 什么结果算通过：`.engine/report.html` 生成且非空，包含环境诊断、重复拦截和放行数据，以及 Skill 和命令使用记录。
- 证据：命令输出和 `.engine/evidence/report-flow-57d0dbe2.json`。
- 已知的坑：页面脚本的路由、筛选和空数据状态另由 Node 测试覆盖；布局和视觉效果用浏览器检查。
- 界面语言：页面文案集中在 `src/vibe_engine/report_messages.py`，模板里用 `t("英文原文")` 和静态的 `{{英文原文}}` 引用。`report --ui-lang en` 生成英文页面，标题为 `vibe-engine · Repository report`，页面里没有中文。对应 test_report_page_follows_the_interface_language、test_report_text_keys_match_the_chinese_catalog，以及 Node 渲染测试 test_report_routes_render_with_and_without_local_history 的 en 用例。2026-12-13 用无头 Chrome 检查过中英文的宽屏、深色页面，英文不撑破布局。

## 自动修复

- `vibe-engine fix --dry-run` 列出从项目根目录执行的 Ruff 和 ShellCheck 参数。test_preview_lists_real_commands 验证含空格的文件名、安全选项、严重度和 Git 补丁命令，test_fix_batches_use_the_same_argv_as_execution 核对分批。
- 从 src/ 执行 `vibe-engine fix --path ./a.py` 仅修复当前文件。裸路径与项目根文件重名时要求消除歧义。空路径、越界、符号链接逃逸及混合合法与非法参数均在写入前拒绝。对应 test_file_scopes_from_subdirectory、test_invalid_path_aborts_all_fixes 和 test_the_report_builds_a_scoped_docs_fix_command。
- 功能：自动修复可以安全修复的违规，改完重新检查。
- 使用者怎么到达：`vibe-engine fix`。
- 入口：`src/vibe_engine/fixing.py`
- 前置条件：仓库里装了 ruff 和 shellcheck。
- 怎么运行：`sh scripts/verify-engine.sh fix`
- 验证命令：`fix-flow`
- 什么结果算通过：未使用的 import 先被 `check` 报出，`fix` 之后 `check` 通过。
- 证据：命令输出和 `.engine/evidence/fix-flow-39e084e0.json`。
- 已知的坑：只验证了 ruff 的修复，shellcheck 的补丁由单元测试覆盖。

## Python 类型检查

- 入口：在 `engine.toml` 启用 `[mypy]`，运行 `vibe-engine baseline --rule mypy:` 和 `vibe-engine check --gate ci`。
- 前置条件：目标项目的环境里装有 Mypy。
- 验证命令：`mypy-flow`
- 验收：记录旧的类型错误后 CI 通过，新加的类型错误让 CI 失败，报告包含 `mypy:assignment`。

## 仓库接入

- 功能：逐语言选择规则，接入关卡和项目命令，记录基线，运行诊断与首次检查，自动生成 GitHub Actions 工作流。
- 使用者怎么到达：`vibe-engine init`、`vibe-engine init --with-mypy`、`vibe-engine doctor`。
- 入口：`vibe-engine init`，实现位于 `src/vibe_engine/cli.py`。
- 怎么运行：`sh scripts/verify-engine.sh init-shell`
- 验证命令：`init-flow`
- 关卡：收工运行 `init-cli-dispatch`，用 `tests/test_cli_contracts.py::test_init_dispatches_noninteractive_install` 检查 `init --no-commands` 分发、配置和提交钩子的安装。共享接入代码、配置和集成脚本改动会在提交触发完整 `init-flow`，CI 始终执行该流程。向导交互单独由 `init-wizard-flow` 覆盖。
- 什么结果算通过：`init` 记录存量，完成诊断和首次检查。启用模板生成时，CI 默认固定本机版本，能提示重复工作流，并在显式覆盖时使用指定安装来源。已有 Mypy 配置的仓自动绑定，显式绑定可预览。
- 证据：命令输出和 `.engine/evidence/init-flow-3016c292.json`。
- 首次接入的范围：仓库里没有 Claude Code 或 Codex 痕迹时，只给 PATH 上找得到的 agent 装钩子和 Skill，都找不到就不装，见 test_init_without_repo_traces_installs_agents_found_on_path。环境诊断不列未使用的 agent，见 test_doctor_skips_codex_review_when_codex_is_not_used。init 自己生成的功能地图和 Skill 不算用户的 Markdown，不触发 `[docs]` 提示，见 test_markdown_hint_ignores_files_generated_by_init。
- 输出：每个 agent 钩子文件折叠成一行，例如 `.claude/settings.json：已加入 6 类钩子`，见 test_init_summarizes_agent_hooks_per_file_without_duplicates。输出被 `| head` 截断时安静退出（退出码 141），见 test_closed_stdout_pipe_exits_quietly。
- 非 Git 目录：跳过 `.githooks/`、`.gitignore` 和 CI，预览开头提示 `git init`，诊断把提交关卡和 CI 标为已跳过。`git init` 后重跑 `init` 补齐这三项，见 test_init_outside_git_skips_git_parts_and_explains_how_to_finish。
- `engine.toml` 注释跟随界面语言，中英文模板只差注释，见 test_config_templates_differ_only_in_comment_language 和 test_english_init_writes_english_config_that_purge_recognizes。功能地图和 Skill 只有中文模板。

## TypeScript 类型检查

- 入口：`vibe-engine init` 或启用 `[tsc]` 后运行 `vibe-engine baseline --rule tsc:`、`vibe-engine check --gate commit` 和 `vibe-engine doctor`。
- 验证命令：`tsc-flow`。
- 什么结果算通过：存量类型错误在源码行移动后仍被基线覆盖，新诊断能拦截。提交只读取暂存项目配置及源码，且不向工作区写增量缓存。编译器或项目出错时检查失败，放宽范围时守卫给出提示。
- 证据：`.engine/evidence/tsc-flow-8baf0708.json`。另用 TypeScript 5.9.3 的 composite 项目验证过暂存区拦截和缓存清理。

## JS / TS 调试预设

- 入口：启用 `preset:js-debugging` 后运行 `vibe-engine rules verify` 和 `vibe-engine check`。
- 验证命令：`js-debugging-flow`。
- 什么结果算通过：JavaScript 和 TypeScript 的空 Promise 拒绝回调均被拦截。回退值、日志、重新抛出或有实际恢复行为的回调通过。
- 证据：`.engine/evidence/js-debugging-flow-f62df33a.json`。

## 仓库接入向导

- `vibe-engine init --dry-run --ui-lang zh` 可预览首次接入、快速激活或重新配置。test_preview_is_read_only_in_all_modes 检查文件、Git 索引、配置和仓库命令副作用。test_ui_preference_and_overrides 检查默认英文、Git 偏好和临时覆盖，test_translation_keys_and_placeholders 核对语言资源。
- Review 页按原型顺序显示 Changes、Installation、Checks to be relaxed 和 Commands；Reason 在切到命令时保持可见，`PgUp`/`PgDn`/`Home`/`End` 可滚动，多字段编辑 Esc 逐字段回退。test_tui_review_keeps_the_reason_visible_and_uses_row_hints、test_tui_review_keeps_the_reason_while_moving_to_commands 和 test_tui_escape_walks_back_through_fields_and_keeps_the_draft 覆盖。
- Review 页漏填理由时焦点自动回到 Reason 输入框，已勾选的命令状态不变；底部提示只列当前真正可用的键：只有 1 个交互行时不提示 `↑↓`，焦点在 Reason 输入框时只提示 `PgUp/PgDn`（`Home`/`End` 归输入框）。test_tui_review_focuses_the_reason_after_a_missing_reason 和 test_tui_review_hints_match_the_keys_that_work 覆盖。
- 中文 `--help` 同时翻译 Python 3.10+ 的 `options:` 和 3.9 的 `optional arguments:`，两版段标题一致。test_localize_help_translates_the_python_39_options_heading 直接调用 `_localize_help`，不依赖运行解释器版本。
- `ignore` 与克隆激活共用的确认框按 Esc 立即取消，不再等待转义序列；Esc 永远返回否，不取默认值。test_confirm_accepts_only_expected_keys 覆盖。
- 已有接入仓的激活确认选 `n` 或直接回车时直接退出并提示 `--advanced`，不再进入完整重配向导。test_clone_prompt_declines_without_opening_the_full_wizard 覆盖。
- Codex 停止钩子的状态文案随界面语言切换；`doctor` 的 Codex 审查表头为“审查状态”；编辑钩子摘要固定为 `[规则] L行号：说明`。对应 test_init_for_codex_only_writes_codex_files、test_doctor_separates_codex_review_and_config_warnings 和 test_edit_brief_caps_message_and_locations。
- 语言探测按 `--ui-lang`、`VIBE_ENGINE_UI_LANG`、一次 `git config --get`、`LC_ALL`/`LC_MESSAGES`/`LANG`、英文的顺序；`--version` 和仓库外没有全局 Git 配置时不启动 git。test_language_resolution_priority、test_language_lookup_skips_git_without_a_repository_or_version 和 test_language_lookup_uses_a_single_git_call 覆盖。
- 从子目录运行 `vibe-engine init --yes`，优先使用当前 Git 边界内最近的项目配置。test_init_from_subdirectory_respects_git_boundaries 覆盖克隆激活和内嵌仓库首次接入。文档 CI 在构建前运行 `python scripts/check-cli-docs.py`，核对实际命令树和长选项清单。
- 入口：首次运行 `vibe-engine init`，或用 `vibe-engine init --advanced` 调整完整配置。已有配置的新克隆可运行 `vibe-engine init --yes` 激活本地钩子。
- 验证命令：`init-wizard-flow`。
- 什么结果算通过：首次接入最多两页，混合语言合并显示。完整模式能独立接入测试命令，调整文档路径、Git 和开发计划策略、Agent 检查及安装范围。快速激活使当前 Git 钩子生效，保留配置和基线字节，跳过仓库命令与首次检查。会话启动时提示未激活的提交钩子。
- 证据：`sh scripts/run-tests.sh tests/test_init_wizard.py` 的结果和对应验证记录。

## Git 忽略规则

- `vibe-engine ignore --ui-lang zh` 单次切换中文。test_ignore_confirmation_and_language_preference 覆盖仓库偏好和英文覆盖。
- test_nested_future_basename_exception 在 init 和 ignore 两条入口验证嵌套目录中尚未出现的 README.md 例外。test_unrelated_file_exception_does_not_hide_suggestion 确认 web/*.md 例外不会妨碍 web/node_modules/ 建议。
- 入口：首次 `vibe-engine init` 自动导入，`--no-gitignore` 跳过。`vibe-engine ignore` 扫描当前 Git 工作树，交互确认或 `--apply` 一次导入。
- 验证命令：`gitignore-flow`。
- 自动导入：`.DS_Store` 为通用规则。Python 源码或项目标记启用字节码、虚拟环境和工具缓存规则。`package.json` 启用 `node_modules/`。目录规则遇到明确指向其内部的例外时跳过。对应 `test_first_init_imports_defaults_for_detected_projects`、`test_init_before_git_and_opt_out` 和 `test_init_preserves_scoped_exceptions_for_future_files`。
- 扫描：使用 Git 当前未跟踪且可见的路径，按实际位置建议规则。建议涵盖已知缓存、依赖目录、Python 字节码、`.DS_Store`、`.env` 和 `.env.local`。建议显示一条命中路径，不读取文件内容。对应 `test_ignore_previews_from_subdir_and_apply_preserves_index`。
- 确认与写入：非交互下默认预览；交互确认使用与 `init` 相同的 prompt_toolkit 按键，直接回车或 `n` 取消，`y` 写入。已有规则保持原顺序和内容，Git 标记为显式例外的命中路径保留。再次扫描已导入的路径得到空结果。仓库索引保留。对应 `test_ignore_confirmation_and_language_preference`、`test_ignore_respects_explicit_exceptions_and_other_ignore_sources`、`test_ignore_detects_changes_during_confirmation` 和 `test_ignore_requires_git_and_rejects_symlink`。
- 验收：`vibe-engine verify gitignore-flow` 运行临时 Git 仓库用例，检查 CLI 输出、文件内容和 `git status`。证据由该命令写入 `.engine/evidence/`。

## 提交时功能验证

- 入口：普通 `git commit` 调用 `vibe-engine check --gate commit`。
- 验证命令：`tests-fast` 在相关改动的提交关卡运行，CI 通过 `tests-ci` 执行同一批回归测试，包括 `tests/test_verify_layer.py`。
- 验收：标记 `defer_to_commit` 的命令由暂存快照驱动。工作区验证记录不能代替暂存验证。同一 HEAD 与暂存树的重试可复用已有成功记录，重新暂存改动后会再验，CI 始终实跑。

## 项目卸载

- 功能：预览和撤销项目接入，按需清理规则、基线和功能地图。
- 使用者怎么到达：`vibe-engine uninstall`、`vibe-engine uninstall --yes --purge`。
- 入口：`src/vibe_engine/uninstall.py`
- 怎么运行：`sh scripts/verify-engine.sh uninstall`
- 验证命令：`uninstall-flow`
- 什么结果算通过：预览不写文件，执行后移除项目钩子和工作流、恢复 Git 钩子设置，并保留混合配置里的原有设置。只有显式清理才删除接入生成的数据。
- 接入后只 `git add`、没提交就卸载：生成文件删除并移出暂存区，`core.hooksPath` 还原，`git status` 不留 `AD`，见 test_uninstall_after_staging_setup_removes_hook_and_index_entries。已提交的 `.githooks/pre-commit` 仍保留，见 test_uninstall_keeps_a_committed_shared_hook。

## 分发包检查

- 入口：发布工作流的 `Build and test distributions` 步骤。
- 怎么运行：发布时自动运行；也可手动运行 `sh scripts/check-dist.sh`。
- 什么结果算通过：构建并检查源码包和 wheel 的内容，在独立环境安装解包后的源码，用两个独立进程运行随包测试。全部通过后，发布流程才会取得已验证的两个包。
- 证据：发布工作流的包内容检查与测试输出。

## 导入图与循环依赖

- 功能：检查仓内 Python 与 JS/TS 的运行时循环依赖，生成标注循环、边界违规和类型导入的 Mermaid 图。
- 入口：`vibe-engine graph`、`vibe-engine check --gate commit` 和 `vibe-engine check --gate ci`。
- 验证命令：`architecture-flow`
- 什么结果算通过：运行时循环逐边报出、仅类型的边不构成循环、收工检查保留循环基线、图输出可聚合和聚焦。
- 证据：`.engine/evidence/architecture-flow-917b1481.json`。

## 冻结路径

- 功能：阻止本轮或相对基准分支改动冻结路径，覆盖重命名和删除。
- 入口：`[[frozen]]`、`vibe-engine guard --base <ref>` 和 `vibe-engine hook stop`。
- 验证命令：`freeze-flow`
- 什么结果算通过：已到期的冻结只提示，基准分支的有效冻结在自身配置被改动后仍能检出对应路径的变更。
- 证据：`.engine/evidence/freeze-flow-c58aa7d6.json`。

## 文档链接检查

- 功能：拦住 Markdown 断链和可解析的根路径链接，提供安全的相对路径修复。
- 入口：`src/vibe_engine/checks/doclinks.py`
- 怎么运行：`sh scripts/verify-engine.sh docs`
- 验证命令：`docs-flow`
- 什么结果算通过：根路径修复保留查询和锚点。删除链接目标而不改 README，收工和提交均报断链。恢复目标后 CI 通过。

## Git 工作流

- 入口：`vibe-engine git sync`、`vibe-engine git start`、`vibe-engine git finish`、编辑前钩子和 Git `pre-push`。
- 验证命令：`git-workflow-flow`
- 证据：临时裸远程和克隆覆盖过期基准、工作树隔离、候选校验、拒绝后重试、模式切换和钩子安装卸载。启用按改动验证时，提交检查使用暂存内容，交付和直推使用候选差异，远端 CI 执行全套命令。

## 本地推送验证复用

- 入口：`vibe-engine git finish --push` 与 Git `pre-push`。
- 验证命令：`git-push-reuse-flow`。
- 什么结果算通过：`finish --push` 与本次同一远程、基准和候选匹配时只验证一次；直接推送、不匹配或复用凭证已消费时仍独立验证。验证失败不更新远端引用。

## 工作树回收

- 入口：`vibe-engine git start`、`git sync`、`git finish` 和 `git cleanup`。
- 验证命令：`worktree-cleanup-flow`
- 什么结果算通过：远端 PR 合并后，下一次 start 或 sync 安全快进基准并核对已验证的分支提交。含用户文件、额外提交或平台状态不明的工作树保留。

## 工作树依赖

- 入口：`vibe-engine deps prepare`、`git start` 和 `git finish`。
- 验证命令：`worktree-deps-flow`
- 什么结果算通过：独立工作树可以离线安装各自指定的版本，安装失败可以重试，workspace 依赖按锁文件根准备。

## 依赖迁移

- 入口：`vibe-engine deps migrate`。
- 验证命令：`dependency-migration-flow`
- 什么结果算通过：在隔离副本中完成冻结安装和项目验证，成功后应用；验证失败或源文件变化时保留原项目。

## 包管理器迁移 skill

- 入口：`vibe-engine init` 安装 `package-manager-migration`，在 Claude Code 或 Codex 中加载。
- 验证命令：`package-manager-migration-skill-flow`
- 什么结果算通过：通过初始化入口为两个 Agent 安装完整的迁移指引，仓库中的副本与发布模板一致。

## 开发计划目录

- 入口：`[development_plans]`、`vibe-engine init` 及 Agent 的会话、写入前和收工钩子。
- 验证命令：`development-plans-flow`
- 什么结果算通过：标记计划写到错误目录时被拦截，普通文档可继续编辑；自动同步忽略规则，并保留用户已有的规则。

## pytest 本地自动选测

- 命令行含 --doctest-glob 时，纯 Markdown 修改也要跑套件。test_doctest_in_invocation_checks_staged_docs 验证收工、提交和 CI，提交检查读取暂存版本。
- 入口：Agent 收工钩子和 `vibe-engine check --gate commit`。普通 pytest 套件根据本轮或暂存改动，选择直接和间接依赖的测试。
- 验证命令：`pytest-selection-flow`。
- 验收：工作区和暂存区内容不同时，提交关卡只按暂存快照运行。修改公共配置或无法关联的模块时运行原套件。CI 能发现选测范围外的失败，带验证记录的功能命令始终按原范围执行。
