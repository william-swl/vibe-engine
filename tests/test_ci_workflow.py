from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from conftest import Repo

from vibe_engine.scaffold import GIT_HOOK, workflow_template

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/vibe-engine.yml"


def test_ci_runs_gates_without_local_hook_diagnostics(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    if (ROOT / "PKG-INFO").is_file():
        source = workflow_template(repo.root, mypy_enabled=False)
    else:
        source = WORKFLOW.read_text(encoding="utf-8")
    workflow = yaml.safe_load(source)
    steps = workflow["jobs"]["check"]["steps"]
    gates = [(step["run"], step.get("if")) for step in steps if step.get("run", "").startswith("vibe-engine ")]

    assert gates == [
        ("vibe-engine check --gate ci", None),
        ('vibe-engine guard --base "origin/$BASE_REF"', "github.event_name == 'pull_request'"),
        (
            'vibe-engine guard --base "$BEFORE_SHA"',
            "github.event_name == 'push' && !github.event.created && !github.event.deleted",
        ),
    ]

    repo.configure()
    repo.write("check_probe.py", "value = 1\n")
    repo.write(".githooks/pre-commit", GIT_HOOK).chmod(0o755)
    repo.commit_all()
    base = repo.git("rev-parse", "HEAD")
    repo.git("update-ref", "refs/remotes/origin/main", base)
    monkeypatch.setenv("BASE_REF", "main")
    monkeypatch.setenv("BEFORE_SHA", base)
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=os.pathsep)

    for command, _ in gates:
        result = subprocess.run(["sh", "-ec", command], check=False, cwd=repo.root, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
