---
name: correction-to-rule
description: Turn one correction given to an agent into an enforceable check, or proactively find mistakes the agent keeps repeating and eliminate them class by class. Use when the user corrects how something was written, when code review shows a recurring anti-pattern, when the user says "don't write it like this again" or "make this a rule", or when the finish check keeps blocking the same rule. Not for one-off requirement changes.
---

# Turn a correction into a rule

A correction only lasts for the current conversation; written as a check, it applies to every later change. Pick the first workable approach in the order below, and do not simply add a sentence to AGENTS.md.

## 0. Proactively find recurring mistakes (also useful when nobody corrected anything)

Read the following and group the mistakes by class. Something counts as a class only when it appears twice.

- `vibe-engine stats --attention`: rules that were let through, and rules blocked repeatedly across sessions.
- Recent revert and fix commits (`git log --grep='^fix\|^revert' -n 50`), review comments, and comments that explain why a detour was taken.
- `vibe-engine rules`: which rules block the most, and which have no bad example.

## 1. Decide which layer it belongs to

1. **Remove it by design**: can an API or structure change make the wrong form impossible to write? If so, do that first.
2. **Constrain valid forms with types**: `Literal` or `Enum` for fixed values, `TypedDict` or dataclasses for fixed dict shapes, `Protocol` for interfaces that rely on part of the behavior. Validate external input at runtime, then convert it to typed data. Enable `[mypy]` so the types are enforced in the gates.
3. **Ban an API or module**: use `vibe-engine rule ban`.
4. **Wrong dependency direction** (one layer must not import another): use `vibe-engine rule boundary`.
5. **A generic lint rule already covers it**: enable it in `[ruff].extend_select` in `engine.toml`, then add this repository's correct approach with `vibe-engine rule guide`.
6. **None of the above can express it, but the behavior is observable**: write a behavior test or check script that fails, and register it as a `[[command]]` in `engine.toml`. The test asserts results a user can see, not internals: it must fail when the behavior is deliberately broken and keep passing when only the internals change.
7. **It truly needs judgment and cannot be checked mechanically**: only then write it into AGENTS.md, and tell the user it cannot be enforced.

## 2. Write the rule

Every rule must answer three questions. The command refuses to accept it, or does not count it as proven, if one is missing:

- `--why`: what problem this way of writing causes.
- `--instead`: what to do and where to find it. Name a concrete function, module or doc path, not "don't do this". When you name a path, `vibe-engine doctor` checks that it exists.
- `--bad`: a piece of code the rule should block, taken from a real mistake. `--good` is a similar form that must not be blocked. `vibe-engine rules verify` uses them to check the rule still matches, and CI runs it too.

```bash
vibe-engine rule ban time.sleep \
  --why "Waiting for state changes with sleep slows the flow and hides races." \
  --instead "Call app.waiting.wait_until(condition, timeout); see tests/test_waiting.py for an example." \
  --bad $'import time\ntime.sleep(1)' \
  --good $'import time\ntime.time()' \
  --path src --except src/app/waiting.py

vibe-engine rule boundary app.ui --forbid app.db \
  --why "Querying the database directly from the UI layer lets every schema change ripple through all pages." \
  --instead "Fetch data through functions in app.services, and add what is missing there." \
  --bad "from app.db import session" --good "from app.services import load"

vibe-engine rule guide ruff:BLE001 \
  --instead "Catch specific exceptions; when a catch-all is truly needed, use app.errors.report() at the entry point only."
```

Shell and JS/TS forms (choose the language with `--lang`; pick exactly one target):

```bash
vibe-engine rule ban --lang shell --command eval \
  --why "eval executes a string as a command, and one quoting mistake becomes an injection." \
  --instead "Build the command with an array; see scripts/lib/run.sh for an example." \
  --bad 'eval "$cmd"'

vibe-engine rule ban --lang js --import react --names useEffect \
  --why "useEffect hides data flow after rendering, and agents tend to write redundant syncs." \
  --instead "Use derived state or event handlers; see src/hooks/use-selection.ts for an example." \
  --bad "import { useEffect } from 'react'"

vibe-engine rule ban --lang js --call setTimeout \
  --why "Bare timers leak and are hard to test." \
  --instead "Use schedule() from src/lib/scheduler.ts." \
  --bad "setTimeout(() => work(), 100)"

vibe-engine rule boundary packages/ui --lang js --forbid apps/app \
  --why "If shared UI depends on application code, it cannot be released on its own." \
  --instead "Move the shared parts into packages/ui or packages/types."
```

For special forms that none of the above can express, use `--pattern '<ast-grep pattern>' --name <rule name>` (supported for Python, Shell and JS/TS).

`--path` limits where the rule applies, and `--except` leaves out the one place that may use it (for example the module that wraps it).

Without `--bad`, the command tells you how many places the rule matches now. If it matches 0 places and there is no `--bad`, the rule is not yet proven to match anything: add `--bad` and run `vibe-engine rules verify`.

## 3. Handle existing code

Run `vibe-engine check` to see how many places in existing code the new rule matches. When there are many, run `vibe-engine report` and look at the distribution by rule and directory in the generated `.engine/report.html` before deciding where to clean up first.

- Few matches: fix them directly.
- Many matches: run `vibe-engine baseline --rule <rule name>` (for example `banned:time.sleep`) to record the existing ones in the baseline, so only new ones are blocked. Tell the user how many existing matches there were.
- Do not use `vibe-engine baseline --reset`: it lets new violations of every rule through.

## 4. Report

For each class of mistake, tell the user:

- Evidence: where it appeared (commits, review comments, blocked records).
- Which layer you chose, and why a higher layer would not work.
- Which rule you added, its scope, how many existing matches there were and how you handled them, and what the `--bad` example is.

If the rule would apply to all of the user's repositories, say so and let the user decide whether to move it into shared rules. If a blocked rule was actually a false positive, record it with `vibe-engine feedback <rule> --false-positive --note '…'`.

## Do not

- Do not remind future readers with comments, docstrings or bare strings, and do not add `noqa`, `type: ignore`, `@ts-ignore`, `eslint-disable` or `# shellcheck disable`.
- When a comment ban blocks you, do not just delete the comment and keep the practice it was defending: fix the practice first.
- Do not delete a rule, relax its scope or widen `exclude` to make a check pass. When it is truly needed, ask the user first; after they agree, add a `[[loosened]]` entry at the end of `engine.toml` (`what` is the exact line from the finish report, `why` is the reason, `date` is today's date). Without that entry, the finish check and CI both block.
