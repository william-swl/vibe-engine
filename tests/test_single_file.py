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
    repo.write("src/app/core.py", "import time\ntime.sleep(1)\n")
    repo.write("web/ok.ts", "setTimeout(() => 1, 5)\n")
    capsys.readouterr()
    assert hook.edit(edit_payload(repo, "src/app/core.py")) == hook.BLOCK
    err = capsys.readouterr().err
    assert "src/app/core.py" in err and "[banned:time.sleep] L2：slow 改用：wait" in err
    assert "web/ok.ts" not in err and "vibe-engine fix" not in err and hook.GUIDANCE not in err
    assert len(err.rstrip("\n")) <= hook.EDIT_BRIEF_BUDGET
    event = events.load(repo.root)[-1]
    assert event["output_chars"] == len(err)
    assert "src/app/core.py" not in json.dumps(event) and "time.sleep(1)" not in json.dumps(event)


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
    repo.write("src/app/core.py", "import time\ntime.sleep(1)\n")
    assert hook.edit(edit_payload(repo, "src/app/core.py")) == 0
    repo.configure(CONFIG.replace("[rules]", "[hook]\non_edit = false\n\n[rules]"))
    main(["baseline", "--root", str(repo.root), "--reset"])
    repo.write("src/app/core.py", "import time\ntime.sleep(1)\ntime.sleep(2)\n")
    assert hook.edit(edit_payload(repo, "src/app/core.py")) == 0


def test_edit_events_do_not_count_as_stop_hook_runs(repo: Repo) -> None:
    from vibe_engine import stats

    baselined(repo)
    repo.write("src/app/core.py", "import time\ntime.sleep(1)\n")
    hook.edit(edit_payload(repo, "src/app/core.py"))
    recorded = events.load(repo.root)
    assert recorded[-1]["gate"] == "edit" and recorded[-1]["outcome"] == "edit-block"
    assert stats.summarize(recorded) is None


@pytest.mark.parametrize(("mode", "expected"), [("hard", 0), ("all", hook.BLOCK)])
def test_edit_mode_defers_intermediate_findings_but_stop_blocks(
    repo: Repo, capsys: pytest.CaptureFixture[str], mode: str, expected: int
) -> None:
    rel = "src/app/core.py"
    repo.configure(CONFIG.replace('["SIM"]', '["SIM", "C901"]') + f'\n[hook]\non_edit = "{mode}"\n')
    repo.write(rel, "x = 1\n")
    assert main(["baseline", "--root", str(repo.root)]) == 0
    repo.commit_all()
    capsys.readouterr()
    payload = edit_payload(repo, rel)
    assert hook.prompt(payload) == 0
    branches = "".join(f"    if arg == {index}:\n        return {index}\n" for index in range(11))
    repo.write(rel, "import os  # note\nimport sys\nimport sys\nx = missing\ndef branch(arg):\n    temp = 1\n" + branches)
    assert hook.edit(payload) == expected
    edit_err = capsys.readouterr().err
    assert bool(edit_err) == bool(expected)
    assert hook.stop(payload) == hook.BLOCK
    output = capsys.readouterr()
    deferred = ("ruff:F401", "ruff:F821", "ruff:F841", "ruff:F811", "ruff:C901", "engine:comment-ban")
    assert all(rule in output.err for rule in deferred)
    assert events.load(repo.root)[-1]["output_chars"] == len(output.err)


@pytest.mark.parametrize(
    ("rel", "text", "rule"),
    [
        ("src/app/core.py", "x = 1  # noqa: F401\n", "engine:no-suppression"),
        ("src/app/ui/page.py", "from app.db import session\n", "boundary:"),
        ("src/app/core.py", "def broken(:\n", "ruff:"),
        ("locked/schema.txt", "new contents\n", "frozen:locked/schema.txt"),
    ],
)
def test_hard_mode_reports_immediate_rules(
    repo: Repo, capsys: pytest.CaptureFixture[str], rel: str, text: str, rule: str
) -> None:
    repo.configure(CONFIG + '\n[[frozen]]\npaths = ["locked/schema.txt"]\nwhy = "stable"\ninstead = "create a version"\n')
    repo.write(rel, "x = 1\n")
    assert main(["baseline", "--root", str(repo.root)]) == 0
    capsys.readouterr()
    repo.write(rel, text)
    assert hook.edit(edit_payload(repo, rel)) == hook.BLOCK
    assert f"[{rule}" in capsys.readouterr().err
    assert rel not in json.dumps(events.load(repo.root)[-1])


def test_edit_dedup_is_per_file_and_rule_and_clears_on_fix_or_prompt(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    baselined(repo)
    rel = "src/app/core.py"
    payload = edit_payload(repo, rel)
    with_banned_call = "import time\ntime.sleep(1)\n"
    repo.write(rel, with_banned_call)
    assert hook.edit(payload) == hook.BLOCK
    capsys.readouterr()
    assert hook.edit(payload) == 0
    assert capsys.readouterr().err == ""
    assert events.load(repo.root)[-1]["outcome"] == "edit-dedup"
    assert events.load(repo.root)[-1]["output_chars"] == 0
    other = "src/app/other.py"
    repo.write(other, with_banned_call)
    assert hook.edit(edit_payload(repo, other)) == hook.BLOCK
    capsys.readouterr()
    repo.write(rel, with_banned_call + "x = 1  # noqa: F401\n")
    assert hook.edit(payload) == hook.BLOCK
    err = capsys.readouterr().err
    assert "engine:no-suppression" in err and "banned:time.sleep" not in err
    repo.write(rel, "x = 1\n")
    assert hook.edit(payload) == 0
    repo.write(rel, with_banned_call)
    assert hook.edit(payload) == hook.BLOCK
    assert hook.prompt(payload) == 0
    assert hook.edit(payload) == hook.BLOCK


def test_edit_brief_caps_message_and_locations() -> None:
    violations = [
        Violation(f"banned:api{rule}", "core.py", line, "a" * 2000, "")
        for rule in range(12)
        for line in range(1, 6)
    ]
    text, shown = hook.edit_brief(violations)
    assert len(text) <= hook.EDIT_BRIEF_BUDGET
    assert "L1, L2, L3：" in text and "L4" not in text
    assert 0 < len(shown) < 12 and f"另有 {12 - len(shown)} 条规则" in text
    assert all(f"[{rule}]" in text for rule in shown)


def test_init_registers_the_edit_hook_for_claude_only(repo: Repo) -> None:
    scaffold.init(repo.root, agents=agents.AGENTS)
    assert agents.hook_state(repo.root / agents.HOOK_FILES[agents.CLAUDE], "PostToolUse").present
    assert not agents.hook_state(repo.root / agents.HOOK_FILES[agents.CODEX], "PostToolUse").present
    data = json.loads((repo.root / ".claude/settings.json").read_text(encoding="utf-8"))
    assert data["hooks"]["PostToolUse"][0]["matcher"] == "Write|Edit|MultiEdit"
