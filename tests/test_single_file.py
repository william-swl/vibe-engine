from __future__ import annotations

import json
from collections.abc import Iterable

import pytest
from conftest import Repo

from vibe_engine import agents, events, hook, scaffold
from vibe_engine.cli import main
from vibe_engine.config import load_config
from vibe_engine.model import Violation
from vibe_engine.runner import run_check, run_files

CONFIG = (
    'languages = ["python", "shell", "js"]\n'
    + """
[rules]
comment_ban = true
no_suppression = true

[ruff]
enabled = true
extend_select = ["SIM"]

[[banned]]
api = "time.sleep"
why = "slow"
instead = "wait"

[[banned]]
command = "eval"
lang = "shell"
why = "injection"
instead = "arrays"

[[banned]]
call = "setTimeout"
lang = "js"
why = "leaks"
instead = "schedule()"

[[boundary]]
source = "app.ui"
forbidden = ["app.db"]
why = "layers"
instead = "services"
"""
)

FILES = {
    "src/app/ui/page.py": "import time\nfrom app.db import session  # note\nimport os\ntime.sleep(1)\n",
    "src/app/core.py": "def f(x):\n    if x:\n        return True\n    else:\n        return False\n",
    "tools/run.sh": "#!/bin/sh\n# comment\neval \"$X\"\necho $Y\n",
    "web/app.ts": "// comment\nsetTimeout(() => 1, 5)\n",
    "web/ok.ts": "export const ok = 1\n",
}


def keys(violations: Iterable[Violation]) -> list[tuple[str, str, int]]:
    return sorted((violation.rule, violation.path, violation.line) for violation in violations)


def test_checking_one_file_finds_exactly_what_the_full_run_finds_in_it(repo: Repo) -> None:
    repo.configure(CONFIG)
    for rel, text in FILES.items():
        repo.write(rel, text)
    config = load_config(repo.root)
    full = run_check(config, "ci", with_commands=False)
    for rel in FILES:
        single = run_files(config, {rel})
        assert keys(single.violations) == keys(v for v in full.violations if v.path == rel), rel
    assert keys(run_files(config, set(FILES)).violations) == keys(full.violations)


def test_checking_one_file_never_writes_the_baseline(repo: Repo) -> None:
    repo.configure(CONFIG)
    repo.write("src/app/core.py", "x = 1  # old\n")
    main(["baseline", "--root", str(repo.root)])
    before = (repo.root / ".engine/baseline.json").read_text(encoding="utf-8")
    repo.write("src/app/core.py", "x = 1\n")
    run_files(load_config(repo.root), {"src/app/core.py"})
    assert (repo.root / ".engine/baseline.json").read_text(encoding="utf-8") == before


def edit_payload(repo: Repo, rel: str, session: str = "e1") -> str:
    return json.dumps(
        {
            "cwd": str(repo.root),
            "session_id": session,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo.root / rel)},
        }
    )


def baselined(repo: Repo) -> None:
    repo.configure(CONFIG)
    repo.write("src/app/core.py", "x = 1\n")
    repo.write("web/ok.ts", "export const ok = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()


def test_edit_hook_blocks_a_new_violation_in_the_edited_file_only(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baselined(repo)
    repo.write("src/app/core.py", "x = 1  # explain\n")
    repo.write("web/ok.ts", "// someone else\nexport const ok = 1\n")
    assert hook.edit(edit_payload(repo, "src/app/core.py")) == hook.BLOCK
    err = capsys.readouterr().err
    assert "src/app/core.py:1" in err and "web/ok.ts" not in err


def test_edit_hook_passes_a_clean_edit_and_ignores_other_files(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    baselined(repo)
    repo.write("src/app/core.py", "x = 2\n")
    assert hook.edit(edit_payload(repo, "src/app/core.py")) == 0
    repo.write("notes.md", "# hi\n")
    assert hook.edit(edit_payload(repo, "notes.md")) == 0
    assert hook.edit(json.dumps({"cwd": str(repo.root), "tool_input": {"file_path": "/etc/hosts"}})) == 0
    assert capsys.readouterr().err == ""


def test_edit_hook_stays_quiet_without_a_baseline_and_when_switched_off(repo: Repo) -> None:
    repo.configure(CONFIG)
    repo.write("src/app/core.py", "x = 1  # note\n")
    assert hook.edit(edit_payload(repo, "src/app/core.py")) == 0
    repo.configure(CONFIG.replace("[rules]", "[hook]\non_edit = false\n\n[rules]"))
    main(["baseline", "--root", str(repo.root), "--reset"])
    repo.write("src/app/core.py", "x = 1  # note\ny = 2  # more\n")
    assert hook.edit(edit_payload(repo, "src/app/core.py")) == 0


def test_edit_events_do_not_count_as_stop_hook_runs(repo: Repo) -> None:
    from vibe_engine import stats

    baselined(repo)
    repo.write("src/app/core.py", "x = 1  # explain\n")
    hook.edit(edit_payload(repo, "src/app/core.py"))
    recorded = events.load(repo.root)
    assert recorded[-1]["gate"] == "edit" and recorded[-1]["outcome"] == "edit-block"
    assert stats.summarize(recorded) is None


def test_init_registers_the_edit_hook_for_claude_only(repo: Repo) -> None:
    scaffold.init(repo.root, agents=agents.AGENTS)
    assert agents.hook_state(repo.root / agents.HOOK_FILES[agents.CLAUDE], "PostToolUse").present
    assert not agents.hook_state(repo.root / agents.HOOK_FILES[agents.CODEX], "PostToolUse").present
    data = json.loads((repo.root / ".claude/settings.json").read_text(encoding="utf-8"))
    assert data["hooks"]["PostToolUse"][0]["matcher"] == "Write|Edit|MultiEdit"
