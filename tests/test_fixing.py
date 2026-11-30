from __future__ import annotations

import pytest

from conftest import NO_RUFF, Repo
from vibe_engine import fixing
from vibe_engine.cli import main
from vibe_engine.config import load_config
from vibe_engine.runner import run_check

OFF = NO_RUFF + "[shellcheck]\nenabled = false\n"


def test_auto_fix_commands_scope_themselves() -> None:
    assert fixing.auto_fix_command("ruff:F401", ["a.py", "src/b.py"]) == "ruff check --fix --select F401 -- a.py src/b.py"
    many = [f"pkg{n}/m.py" for n in range(30)]
    assert fixing.auto_fix_command("ruff:F401", many).endswith(" ".join(sorted(many)))
    assert fixing.auto_fix_command("shellcheck:SC2086", ["a b.sh"]).startswith("for f in 'a b.sh';")
    assert fixing.auto_fix_command("engine:comment-ban", ["a.py"]) is None
    assert fixing.auto_fix_command("ruff:F401", []) is None


def test_fix_removes_safe_violations_and_leaves_the_rest(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure("")
    repo.write("a.py", "import os\nimport sys\n\n\ndef f(x=[]):\n    return x\n")
    assert main(["fix", "--dry-run", "--root", str(repo.root)]) == 0
    assert "ruff check --fix --select F401 -- a.py" in capsys.readouterr().out
    assert "import os" in (repo.root / "a.py").read_text(encoding="utf-8")
    main(["baseline", "--root", str(repo.root)])
    main(["fix", "--root", str(repo.root)])
    text = (repo.root / "a.py").read_text(encoding="utf-8")
    assert "import os" not in text and "import sys" not in text and "x=[]" in text
    result = run_check(load_config(repo.root))
    assert {violation.rule for violation in result.violations} == {"ruff:B006"}
    assert "没有可以安全自动修复" in _run_fix(repo, capsys)


def _run_fix(repo: Repo, capsys: pytest.CaptureFixture[str]) -> str:
    capsys.readouterr()
    main(["fix", "--root", str(repo.root)])
    return capsys.readouterr().out


def test_fix_can_be_limited_by_rule_and_path(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure("")
    repo.write("a.py", "import os\n")
    repo.write("b/c.py", "import sys\n")
    main(["fix", "--path", "b", "--root", str(repo.root)])
    assert (repo.root / "a.py").read_text(encoding="utf-8") == "import os\n"
    assert (repo.root / "b/c.py").read_text(encoding="utf-8") == ""
    capsys.readouterr()
    main(["fix", "--rule", "shellcheck:", "--root", str(repo.root)])
    assert "没有可以安全自动修复" in capsys.readouterr().out


def test_fix_applies_shellcheck_patches(repo: Repo) -> None:
    repo.configure('languages = ["shell"]\n')
    repo.write("run.sh", '#!/bin/bash\nz="a b"\necho $z\n')
    assert main(["fix", "--root", str(repo.root)]) == 0
    assert 'echo "$z"' in (repo.root / "run.sh").read_text(encoding="utf-8")
