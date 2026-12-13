# Feature map

List this repository's features from the user's point of view, so people and agents share the same names. Give each feature one section: how to reach it, how to run it, and what counts as a pass.

When an agent changes files that belong to a feature, it must verify that feature before finishing: `vibe-engine verify <command name>`. A passing run records evidence for the current file contents, and changing a single byte invalidates it. To add a verification command for a new feature, use `vibe-engine verify <command name> --add --run '<command>' --files <file glob>`. It runs the command once and writes it to `engine.toml` only if it passes.

## Example: report export

- Feature: export an input CSV as an HTML report.
- How the user reaches it: run `python scripts/export.py <csv file>`.
- Entry: `scripts/export.py`
- Prerequisites: the repository has `data/sample.csv`.
- How to run: `python scripts/export.py data/sample.csv`
- Verification command: `export-report`
- What counts as a pass: an HTML file is written to the output directory and its row count matches the input.
- Evidence: the command output and `.engine/evidence/export-report.json`.
- Known pitfalls: an empty input file produces no report. That is expected, so do not verify with an empty file.

Requirements:

- One section per feature a user can notice, not per code module.
- "How to run" is a command that can be copied and executed, with sample input.
- "What counts as a pass" is an observable result, never "looks fine". Check side effects too: which files were written, which values were stored.
- The verification command follows the real usage path and does not call internal interfaces. If it cannot run, say why instead of weakening the verification.
- Keep the format of the "Verification command" and "Entry" lines. `vibe-engine doctor` uses them to match the feature map against `engine.toml`.
- Update this file whenever a feature is added, removed or renamed.
