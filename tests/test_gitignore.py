from __future__ import annotations

import sys
from pathlib import Path

import pytest
from conftest import Repo

from vibe_engine.cli import main

INIT_FLAGS = ("--yes", "--no-commands", "--no-baseline", "--agents", "claude")


@pytest.fixture(autouse=True)
def english_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VIBE_ENGINE_UI_LANG", raising=False)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)


def init(repo: Repo, *args: str) -> int:
    return main(["init", "--root", str(repo.root), *INIT_FLAGS, *args])


def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


def test_first_init_imports_defaults_for_detected_projects(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q")
    repo.write("pyproject.toml", '[project]\nname = "sample"\nversion = "1.0"\n')
    repo.write("package.json", "{}\n")
    ignored = repo.write(".gitignore", "")
    existing = b"\xef\xbb\xbf# Local notes\r\n*.bak\r\n.DS_Store\r\n!.DS_Store"
    ignored.write_bytes(existing)
    assert init(repo) == 0
    written = ignored.read_bytes()
    assert written.startswith(b"\xef\xbb\xbf")
    assert written.endswith(existing.removeprefix(b"\xef\xbb\xbf"))
    assert written.count(b"\r\n.DS_Store\r\n") == 1
    assert "common rules to .gitignore" in capsys.readouterr().out
    paths = ["__pycache__/app.pyc", "module.pyc", ".venv/bin/python", ".pytest_cache/lastfailed", "web/node_modules/a/index.js"]
    assert repo.git("check-ignore", "--no-index", *paths).splitlines() == paths
    repo.write(".DS_Store", "local exception")
    assert repo.git("ls-files", "--others", "--exclude-standard", "--", ".DS_Store") == ".DS_Store"
    assert init(repo) == 0
    assert ignored.read_bytes() == written


def test_init_imports_gitignore_once_git_exists_and_honors_opt_out(repo: Repo, tmp_path: Path) -> None:
    skipped = Repo(tmp_path / "skip")
    skipped.write("package.json", "{}")
    skipped.git("init", "-q")
    assert init(skipped, "--no-gitignore") == 0
    assert not (skipped.root / ".gitignore").exists()
    fresh = Repo(tmp_path / "fresh")
    fresh.write("app.py", "print('hello')\n")
    init(fresh)
    assert not (fresh.root / ".gitignore").exists()
    fresh.git("init", "-q")
    init(fresh)
    assert set((fresh.root / ".gitignore").read_text().splitlines()) >= {".DS_Store", "__pycache__/", ".venv/"}


def test_init_preserves_scoped_exceptions_for_future_files(repo: Repo) -> None:
    repo.git("init", "-q")
    repo.write("package.json", "{}\n")
    repo.write("web/.gitignore", "!node_modules/*/README.md\n")
    assert init(repo) == 0
    repo.write("web/node_modules/a/README.md", "keep\n")
    assert repo.git("ls-files", "--others", "--exclude-standard", "--", "web/node_modules") == "web/node_modules/a/README.md"


def test_ignore_previews_from_subdir_and_apply_preserves_index(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo.write(".gitignore", "other.log\n")
    repo.write(".env", "already tracked\n")
    repo.commit_all()
    repo.write(".env.local", "placeholder\n")
    repo.write(".env.example", "placeholder\n")
    repo.write("other.log", "already ignored\n")
    repo.write("web [demo]/node_modules/a/package.json", "{}\n")
    repo.write("web d/node_modules/a/package.json", "{}\n")
    repo.write("dist/bundle.js", "source example\n")
    index = repo.git("ls-files", "--stage")
    monkeypatch.chdir(repo.root / "web [demo]")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["ignore"]) == 0
    output = capsys.readouterr().out
    assert "Found web [demo]/node_modules/a/package.json" in output
    assert "/web\\ \\[demo\\]/node_modules/" in output and "/.env.local" in output
    assert "Run vibe-engine ignore --apply" in output
    assert (repo.root / ".gitignore").read_text() == "other.log\n"
    assert main(["ignore", "--apply"]) == 0
    assert "Added 3 rules" in capsys.readouterr().out
    visible = repo.git("status", "--short", "--untracked-files=all")
    assert ".env.example" in visible and "dist/bundle.js" in visible
    assert ".env.local" not in visible and "node_modules" not in visible
    assert repo.git("ls-files", "--stage") == index
    assert not (repo.root / "engine.toml").exists()
    written = (repo.root / ".gitignore").read_bytes()
    assert main(["ignore", "--apply"]) == 0
    assert "No missing .gitignore rules found." in capsys.readouterr().out
    assert (repo.root / ".gitignore").read_bytes() == written


def test_ignore_confirmation_and_language_preference(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo.git("init", "-q")
    repo.git("config", "--local", "vibe-engine.language", "zh")
    repo.write(".env", "placeholder\n")
    terminal(monkeypatch)
    monkeypatch.setattr("vibe_engine.ui.confirm", lambda message, *, default=False: False)
    assert main(["ignore", "--root", str(repo.root)]) == 0
    assert "已取消，未写入规则。" in capsys.readouterr().out
    ignored = repo.root / ".gitignore"
    assert not ignored.exists()
    monkeypatch.setattr("vibe_engine.ui.confirm", lambda message, *, default=False: True)
    assert main(["ignore", "--root", str(repo.root)]) == 0
    assert "已向 .gitignore 添加 1 条规则。" in capsys.readouterr().out
    assert repo.git("check-ignore", ".env") == ".env"
    assert main(["ignore", "--ui-lang", "en", "--root", str(repo.root)]) == 0
    assert "No missing .gitignore rules found." in capsys.readouterr().out


def test_ignore_respects_explicit_exceptions_and_other_ignore_sources(
    repo: Repo, capsys: pytest.CaptureFixture[str],
) -> None:
    repo.git("init", "-q")
    original = "!.env\n!/.venv/\n!kept/node_modules/README.md\n!later/node_modules/*/README.md\n"
    ignored = repo.write(".gitignore", original)
    repo.write(".git/info/exclude", ".env.local\n")
    repo.write(".env", "keep\n")
    repo.write(".env.local", "already ignored\n")
    repo.write(".venv/bin/tool", "keep\n")
    repo.write("kept/node_modules/README.md", "keep\n")
    repo.write("kept/node_modules/package.json", "{}\n")
    repo.write("nested/.gitignore", "!node_modules/example.js\n")
    repo.write("nested/node_modules/example.js", "keep\n")
    repo.write("nested/node_modules/index.js", "const test = 1;\n")
    repo.write("later/node_modules/a/index.js", "const test = 1;\n")
    repo.write("web/node_modules/index.js", "const test = 1;\n")
    assert main(["ignore", "--root", str(repo.root), "--apply"]) == 0
    assert "Added 1 rule to .gitignore." in capsys.readouterr().out
    assert ignored.read_text().endswith(original)
    repo.write("later/node_modules/a/README.md", "keep when created\n")
    assert repo.git("ls-files", "--others", "--exclude-standard", "--", ".env", ".venv", "**/node_modules/*").splitlines() == [
        ".env", ".venv/bin/tool", "kept/node_modules/README.md", "kept/node_modules/package.json",
        "later/node_modules/a/README.md", "later/node_modules/a/index.js",
        "nested/node_modules/example.js", "nested/node_modules/index.js",
    ]


def test_ignore_detects_changes_during_confirmation(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo.git("init", "-q")
    repo.write(".env", "placeholder\n")
    terminal(monkeypatch)

    def confirm(message: str, *, default: bool = False) -> bool:
        assert "[y/N]" not in message and ".gitignore" in message
        assert default is False
        repo.write(".gitignore", "*.bak\n")
        return True

    monkeypatch.setattr("vibe_engine.ui.confirm", confirm)
    assert main(["ignore", "--root", str(repo.root)]) == 2
    assert ".gitignore changed during confirmation" in capsys.readouterr().err
    assert (repo.root / ".gitignore").read_text() == "*.bak\n"


def test_ignore_requires_git_and_rejects_symlink(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["ignore", "--root", str(repo.root)]) == 2
    assert "Run this command in a Git worktree" in capsys.readouterr().err
    repo.git("init", "-q")
    target = repo.write("original", "*.bak\n")
    (repo.root / ".gitignore").symlink_to(target)
    assert main(["ignore", "--root", str(repo.root), "--apply"]) == 2
    assert "must be a regular file" in capsys.readouterr().err
    assert target.read_text() == "*.bak\n"


@pytest.mark.parametrize("setup", [False, True])
def test_nested_future_basename_exception(repo: Repo, setup: bool) -> None:
    repo.write("package.json", "{}")
    repo.write("web/node_modules/.gitignore", "!README.md\n")
    repo.commit_all()
    repo.write("web/node_modules/pkg/index.js", "")
    assert (init(repo) if setup else main(["ignore", "--root", str(repo.root), "--apply"])) == 0
    name = "web/node_modules/pkg/README.md"
    repo.write(name, "keep")
    assert name in repo.git("status", "--porcelain", "-uall")
    assert "!README.md" in repo.git("check-ignore", "-v", name)


def test_unrelated_file_exception_does_not_hide_suggestion(repo: Repo) -> None:
    repo.git("init", "-q")
    repo.write(".gitignore", "!web/*.md\n")
    repo.write("web/node_modules/pkg/index.js", "")
    assert main(["ignore", "--root", str(repo.root), "--apply"]) == 0
    assert "/web/node_modules/" in (repo.root / ".gitignore").read_text()
