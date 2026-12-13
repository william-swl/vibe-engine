---
name: package-manager-migration
description: Assess, carry out or review a project migration from pip to uv or from npm to pnpm. Use when switching package managers, moving worktree or CI installs to a lockfile, reviewing a migration plan or checking a migration result. Not needed for everyday installs, dependency upgrades, lockfile refreshes or preparing worktrees with the existing configuration.
---

# Migrate a package manager

A migration is done when every affected dependency root installs from the committed lockfile in a clean environment and the project's existing entry points still run. For an assessment or review request, give the scope and evidence first; write to the project only when asked to carry out the migration. If the repository already has a start-of-work flow, enter a task worktree through it.

## Inventory

- Find the dependency roots, workspace members, manifests, lockfiles and existing `[[dependency_root]]` entries. Workspaces that share a lockfile migrate per root. Record the supported Python or Node versions, the package manager version, and any private registry or index with where its credentials come from. Keep platform markers, constraints and local dependencies, and leave credentials in their existing secure channel.
- Find the real install and run entry points: CI, Docker, deployment, test and build scripts, developer docs and worktree setup. For each, confirm the working directory, the dependency set and the command. Separate entries you can update together in this repository from those that must be checked in external systems.
- For Python, check runtime dependencies, dev and docs dependencies, optional extras, editable installs and console scripts. `[project.optional-dependencies].dev` is an extra, and `uv sync --locked` does not install it by default. If you keep the `.[dev]` interface, pass `--extra dev` at every entry that needs dev tools, including worktrees configured through `[[dependency_root]].args`. Before adding `[dependency-groups].dev`, check whether `pip install .[dev]` must still work.
- For JavaScript, check workspace members, cross-package dependencies, `packageManager`, peer dependencies, lifecycle and native build scripts. The pnpm layout can expose packages that were only reachable through npm hoisting. Add the direct dependencies that are actually used, and review build-script approvals against the pinned pnpm version.

## Preview and apply

Reuse `vibe-engine deps migrate` where it applies. Run the preview for the right direction first, pointing `--root` at the chosen dependency root.

```bash
vibe-engine deps migrate --root . --to uv
vibe-engine deps migrate --root frontend --to pnpm
```

1. Check the files, entries to review and limits listed in the preview. What the CLI can update automatically is whatever the preview says. Watch for CI and deployment configuration outside the dependency root, and for complex Dockerfiles or custom repository scripts. When the target lockfile already exists, also check which manager each entry really uses.
2. Add the project's own acceptance with repeatable `--verify 'command'` options. A command runs in the dependency root, and the CLI executes the command and arguments directly. If you need pipes or several commands, call an existing project script or use an appropriate shell explicitly. `--verify` is part of the fingerprint, so the preview and the apply must use the same set.
3. Run the same command again with `--apply --expect <preview fingerprint>`. The migration generates the lockfile, installs and verifies in an isolated copy, and writes back only on success. If the sources or arguments changed, preview again. If the CLI reports an unsupported structure, finish the missing parts in a task worktree following the existing entries and the package manager docs, and run the same acceptance.
4. Review the final diff, and update every remaining entry and lockfile that still points to the old manager. Confirm all roots are discovered automatically or fully specified by `[[dependency_root]]`. Confirm `.venv/` and `node_modules/` are ignored, and that the base used by new worktrees will contain the new manifests and lockfiles.

## Acceptance and handoff

- Verify in an isolated checkout that contains the full migration and has no old `.venv` or `node_modules`; a shared package download cache is fine. Run the real frozen-install entry points, including `vibe-engine deps prepare` (when managed worktrees are used), `uv sync --locked` or `pnpm install --frozen-lockfile`, keeping the extras, dependency groups and other arguments each entry needs. Confirm the lockfile did not change after the install.
- Run the affected tests, type checks, builds and start-up entry points. When CI, Docker or other platforms are involved, verify with the original working directory, runtime and arguments where you can. Make sure the tools come from the new environment, and check that the dependencies each dev, docs or production scenario needs are all present.
- In the handoff, list the dependency roots and entries changed, the commands actually run and their results, and any scenario that could not be verified locally with the reason. To roll back, revert the manifests, lockfiles and calling entries as one change.
