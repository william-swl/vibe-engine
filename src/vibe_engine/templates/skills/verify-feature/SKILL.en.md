---
name: verify-feature
description: Add or update the verification for a feature, and prove it still works after related files change. Use when files covered by a verify = true command in engine.toml changed, when the finish check says "no verification record for the current content", or when adding verification for a new feature.
---

# Verify a feature

"It's fixed" does not count without evidence from a real run. vibe-engine records the evidence: once `vibe-engine verify <command name>` passes, it writes a record for the current file contents, and changing a single byte afterwards invalidates it, so verify again.

## Changed an existing feature

1. Prefer `vibe-engine verify --needed` to list the commands waiting for verification. When the finish report already names the command, run it directly. Read the matching section of `docs/feature-map.md` only when you need prerequisites, sample input or acceptance criteria.
2. Run `vibe-engine verify <command name>`.
3. If it fails, fix the code. Do not edit the verification command to make it pass. If the command is genuinely outdated, tell the user first, then change it and explain why.
4. After it passes, state in the handoff which command ran, the key lines of its output, and the record path `.engine/evidence/<command name>.json`.

## Added a feature or need new verification

1. Write a section for the feature in `docs/feature-map.md`, following the template, including the "Entry" and "Verification command" lines.
2. Pick a command that follows the real usage path: it uses the feature the way a user does. Check side effects too, such as file contents written or values stored. Do not call internal functions or test-only interfaces unless the feature has no other entry.
3. Run `vibe-engine verify <command name> --add --run '<command>' --files <glob of files whose change requires re-verification> --feature '<feature name>'`. It runs the command once and writes it to `engine.toml` only if it passes.
4. Run `vibe-engine doctor` to confirm the feature map and `engine.toml` match.

If the feature exposes an API, a CLI or executable documentation examples, register the project's existing snapshot comparison, reference check or example tests as verification commands. Cover the code, the docs and the verification scripts. Run snapshot generation and read-only verification separately.

## Do not

- Do not weaken a verification to make it pass: deleting assertions, shrinking inputs, skipping side-effect checks.
- Do not hand-write or copy files under `.engine/evidence/`. Only records written by `vibe-engine verify` count, and CI runs the command again.
- If it cannot run, say so and give the reason. Never report "not verified" as "passed".
