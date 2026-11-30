from __future__ import annotations

from pathlib import Path

import pytest
from conftest import Repo

from vibe_engine.cli import main
from vibe_engine.config import BASELINE_NAME


@pytest.mark.parametrize(("name", "source"), [
    ("a.py", "x = 1  # existing\n"),
    ("a.ts", "const x = 1; // existing\n"),
    ("a.sh", "echo a  # existing\n"),
])
@pytest.mark.parametrize("removed", [True, False])
def test_check_reports_source_read_failure_and_preserves_baseline(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    source: str,
    removed: bool,
) -> None:
    repo.configure()
    path = repo.write(name, source)
    assert main(["baseline", "--root", str(repo.root)]) == 0
    baseline = repo.root / BASELINE_NAME
    before = baseline.read_bytes()
    assert name.encode() in before
    original = Path.read_text

    def read_text(self: Path, *args: str | None, **kwargs: str | None) -> str:
        if self == path:
            if removed:
                self.unlink(missing_ok=True)
            else:
                raise PermissionError("protected source")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert main(["check", "--root", str(repo.root)]) == 1
    assert f"无法读取源文件 {name}" in capsys.readouterr().out
    assert baseline.read_bytes() == before
