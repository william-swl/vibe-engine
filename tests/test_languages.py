from __future__ import annotations

import subprocess
from dataclasses import replace

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import baseline, languages
from vibe_engine.config import KNOWN_LANGUAGES, LANGUAGE_EXTENSIONS, ConfigError, language_of, load_config
from vibe_engine.files import all_files, discover, find_named, python_stubs
from vibe_engine.runner import run_check

RULE = '[[banned]]\napi = "print"\nwhy = "not collected"\ninstead = "use logging"\n'


def test_every_known_language_has_a_registered_pack_and_the_reverse() -> None:
    assert set(languages.REGISTRY) == set(KNOWN_LANGUAGES) == set(LANGUAGE_EXTENSIONS)
    assert all(pack.name == name for name, pack in languages.REGISTRY.items())


def test_languages_default_to_every_known_language(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    assert load_config(repo.root).languages == KNOWN_LANGUAGES


@pytest.mark.parametrize(
    "text",
    ['languages = []\n', 'languages = ["cobol"]\n', 'languages = ["python", "python"]\n', 'languages = "python"\n'],
)
def test_invalid_languages_are_rejected(repo: Repo, text: str) -> None:
    repo.configure(text + NO_RUFF)
    with pytest.raises(ConfigError):
        load_config(repo.root)


def test_rule_language_must_be_known_and_enabled(repo: Repo) -> None:
    repo.configure(NO_RUFF + RULE + 'lang = "cobol"\n')
    with pytest.raises(ConfigError, match="lang"):
        load_config(repo.root)
    shell_rule = '[[banned]]\ncommand = "eval"\nlang = "shell"\nwhy = "injection"\ninstead = "use arrays"\n'
    repo.configure('languages = ["python"]\n' + NO_RUFF + shell_rule)
    with pytest.raises(ConfigError, match="没有启用"):
        load_config(repo.root)


def test_rules_default_to_python(repo: Repo) -> None:
    repo.configure(NO_RUFF + RULE)
    config = load_config(repo.root)
    assert [item.lang for item in config.banned] == ["python"]
    assert [item.api for item in config.banned_for("python")] == ["print"]
    assert config.banned_for("shell") == ()


def test_language_of_and_scope_follow_the_extension(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    config = load_config(repo.root)
    assert language_of("src/a.py") == "python"
    assert language_of("src/a.ts") == "js"
    assert language_of("src/a.rb") is None
    assert config.in_scope("src/a.py")
    assert not config.in_scope("src/a.rb")
    assert not config.in_scope("README.md")


def test_unmerged_index_counts_each_working_file_once(repo: Repo) -> None:
    repo.configure(NO_RUFF + RULE)
    names = ("a.py", "a.pyi", "package.json")
    for name in names:
        repo.write(name, "1\n")
    repo.commit_all()
    repo.git("checkout", "-qb", "other")
    for name in names:
        repo.write(name, "2\n")
    repo.commit_all("other changes")
    repo.git("checkout", "-q", "main")
    for name in names:
        repo.write(name, "3\n")
    repo.commit_all("main changes")
    with pytest.raises(subprocess.CalledProcessError):
        repo.git("merge", "other")
    assert len(repo.git("ls-files", "--unmerged").splitlines()) == 9
    repo.write("a.py", "print(1)\n")
    config = load_config(repo.root)
    assert discover(config)["python"] == ["a.py"]
    assert python_stubs(config) == ["a.pyi"]
    assert find_named(config, ("package.json",)) == ["package.json"]
    assert all_files(repo.root) == ["a.py", "a.pyi", "engine.toml", "package.json"]
    initial = run_check(config)
    assert [item.rule for item in initial.new] == ["banned:print"]
    baseline.save(repo.root, baseline.count(initial.new))
    assert run_check(config).ok


def test_discover_groups_files_by_language(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    repo.write("b.py", "x = 1\n")
    repo.write("src/a.py", "x = 1\n")
    repo.write("src/a.ts", "const x = 1;\n")
    repo.write("run.sh", "echo hi\n")
    repo.write("src/skip.rb", "puts 1\n")
    repo.write("dist/bundle.min.js", "x=1\n")
    assert discover(load_config(repo.root)) == {"python": ["b.py", "src/a.py"], "shell": ["run.sh"], "js": ["src/a.ts"]}
    repo.commit_all()
    repo.write("src/new.py", "x = 1\n")
    found = discover(load_config(repo.root))
    assert found == {"python": ["b.py", "src/a.py", "src/new.py"], "shell": ["run.sh"], "js": ["src/a.ts"]}


@pytest.mark.parametrize("listing", ["filesystem", "git", "staged"])
def test_build_directories_are_skipped_only_for_js(repo: Repo, listing: str) -> None:
    repo.configure(NO_RUFF)
    files = ["src/out/app.py", "build/run.sh", "dist/types.pyi", "web/dist/app.js", "web/.next/app.ts", "node_modules/vendor.py"]
    for path in files:
        repo.write(path, "")
    if listing == "git":
        repo.commit_all()
    config = load_config(repo.root)
    if listing == "staged":
        config = replace(config, staged_paths=tuple(files))
    assert discover(config) == {"python": ["src/out/app.py"], "shell": ["build/run.sh"], "js": []}
    assert python_stubs(config) == ["dist/types.pyi"]


def test_tool_versions_name_the_engine_and_every_pack_tool() -> None:
    versions = baseline.tool_versions()
    assert next(iter(versions)) == "vibe-engine"
    assert set(languages.tool_versions()) <= set(versions)
