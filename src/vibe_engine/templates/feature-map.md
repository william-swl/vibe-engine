# 功能地图

从使用者的角度列出本仓的功能，给人和 agent 一套共同的叫法。每个功能一节，写清楚怎么到达、怎么运行、什么结果算通过。

agent 改了某个功能相关的文件，收工前要对这个功能跑一次验证：`vibe-engine verify <命令名>`。通过后 vibe-engine 会记下针对当前文件内容的验证记录，再改一个字节就失效。新增功能的验证命令用 `vibe-engine verify <命令名> --add --run '<命令>' --files <文件 glob>`，它会先实际运行一次，通过才写进 `engine.toml`。

## 示例：报告导出

- 功能：把输入的 CSV 导出成 HTML 报告。
- 使用者怎么到达：运行 `python scripts/export.py <csv 文件>`。
- 入口：`scripts/export.py`
- 前置条件：仓里有 `data/sample.csv`。
- 怎么运行：`python scripts/export.py data/sample.csv`
- 验证命令：`export-report`
- 什么结果算通过：输出目录下生成 HTML，行数与输入一致。
- 证据：命令的输出，和 `.engine/evidence/export-report.json`。
- 已知的坑：输入为空文件时不会生成报告，这是预期行为，验证不要用空文件。

填写要求：

- 一个使用者能感知的功能一节，不按代码模块拆。
- “怎么运行”写可以直接复制执行的命令，带上示例输入。
- “什么结果算通过”写可观察的结果，不写“看起来正常”。要同时看副作用：写了什么文件、存了什么值。
- 验证命令要走真实的使用路径，不调内部接口。跑不了就写明原因，不要削弱验证让它通过。
- “验证命令”和“入口”两行的格式不要改，`vibe-engine doctor` 靠它们核对功能地图和 `engine.toml` 是否对得上。
- 功能增删或改名时同步更新本文件。
