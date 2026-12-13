from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

from vibe_engine.config import CONFIG_NAME
from vibe_engine.messages import LANGUAGE

NO_RUFF = "[ruff]\nenabled = false\n"
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "tester",
    "GIT_AUTHOR_EMAIL": "tester@example.com",
    "GIT_COMMITTER_NAME": "tester",
    "GIT_COMMITTER_EMAIL": "tester@example.com",
}


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root

    def write(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")
        return path

    def configure(self, text: str = NO_RUFF) -> Path:
        return self.write(CONFIG_NAME, text)

    def git(self, *args: str) -> str:
        finished = subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, **GIT_IDENTITY},
        )
        return finished.stdout.strip()

    def commit_all(self, message: str = "base") -> None:
        if not (self.root / ".git").exists():
            self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)


@pytest.fixture(scope="session")
def git_launcher(tmp_path_factory: pytest.TempPathFactory) -> Path | None:
    if sys.platform != "darwin" or shutil.which("git") != "/usr/bin/git":
        return None
    resolved = subprocess.run(["/usr/bin/xcrun", "--find", "git"], capture_output=True, text=True, check=False)
    git = Path(resolved.stdout.strip())
    if resolved.returncode or not git.is_absolute() or git == Path("/usr/bin/git") or not os.access(git, os.X_OK):
        return None
    directory = tmp_path_factory.mktemp("git-toolchain")
    launcher = directory / "git"
    launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(str(git))} "$@"\n', encoding="utf-8")
    launcher.chmod(0o755)
    return directory


@pytest.fixture(autouse=True)
def isolated(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch, git_launcher: Path | None) -> None:
    if git_launcher is not None:
        monkeypatch.setenv("PATH", str(git_launcher), prepend=os.pathsep)
    scratch = tmp_path_factory.mktemp("isolated")
    agent_bin = scratch / "agent-bin"
    agent_bin.mkdir()
    for name in ("claude", "codex"):
        stub = agent_bin / name
        stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(agent_bin), prepend=os.pathsep)
    home = scratch / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    templates = scratch / "git-templates"
    (templates / "hooks").mkdir(parents=True)
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(templates))
    monkeypatch.setenv("VIBE_ENGINE_UI_LANG", "zh")
    LANGUAGE.set("zh")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.chdir(scratch)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)
