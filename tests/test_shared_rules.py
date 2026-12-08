from __future__ import annotations

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import doctor, rules_table, rules_verify
from vibe_engine.cli import main
from vibe_engine.config import ConfigError, load_config
from vibe_engine.guard import run_guard
from vibe_engine.runner import run_check


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


JS = 'languages = ["python", "js"]\n' + NO_RUFF


def test_the_test_integrity_preset_catches_skipped_tests(repo: Repo) -> None:
    repo.configure('extends = ["preset:test-integrity"]\n' + JS)
    repo.write("tests/test_a.py", "import pytest\n\n@pytest.mark.skip\ndef test_a():\n    pass\n")
    repo.write("web/a.test.ts", "it.only('works', () => {})\ndescribe('x', () => { test('ok', () => {}) })\n")
    config = load_config(repo.root)
    rules = {violation.rule for violation in run_check(config, "hook", with_commands=False).violations}
    assert rules == {"banned:pytest.mark.skip", "banned:it.only"}


def test_preset_examples_all_prove_their_rules(repo: Repo) -> None:
    repo.configure('extends = ["preset:test-integrity"]\n' + JS)
    config = load_config(repo.root)
    assert rules_verify.verify(config) == []
    assert rules_verify.unproven(config) == []


@pytest.mark.parametrize("extension", ["js", "ts"])
def test_js_debugging_preset_only_flags_empty_promise_handlers(repo: Repo, extension: str) -> None:
    repo.configure('extends = ["preset:js-debugging"]\n' + JS)
    repo.write(f"web/a.{extension}", """\
        promise.catch(() => {});
        promise.catch(error => {});
        promise.catch((error) => {});
        promise.catch(function() {});
        promise.catch(function(error) {});
        promise.catch(function onFailure(error) {});
        promise.catch(() => fallback);
        promise.catch(error => { log(error); });
        promise.catch(function(error) { throw error; });
        promise.catch(function onFailure(error) { recover(error); });
        promise.catch(onFailure);
        promise.then(() => {});
    """)
    assert cli(repo, "rules", "verify") == 0
    found = run_check(load_config(repo.root), "ci").violations
    assert [(item.line, item.rule) for item in found] == [
        (1, "banned:empty-promise-catch-arrow"),
        (2, "banned:empty-promise-catch-arrow"),
        (3, "banned:empty-promise-catch-arrow"),
        (4, "banned:empty-promise-catch-function"),
        (5, "banned:empty-promise-catch-function"),
        (6, "banned:empty-promise-catch-named-function"),
    ]


def test_inherited_rules_for_a_language_that_is_off_are_dropped_silently(repo: Repo) -> None:
    repo.configure('extends = ["preset:test-integrity"]\nlanguages = ["python"]\n' + NO_RUFF)
    config = load_config(repo.root)
    assert config.banned and all(item.lang == "python" for item in config.banned)


def test_a_local_rule_with_the_same_scope_replaces_the_shared_one(repo: Repo) -> None:
    repo.configure(
        'extends = ["preset:test-integrity"]\n'
        + NO_RUFF
        + '[[banned]]\napi = "pytest.mark.skip"\nwhy = "local reason"\ninstead = "local advice"\n'
    )
    mine = [item for item in load_config(repo.root).banned if item.api == "pytest.mark.skip"]
    assert len(mine) == 1 and mine[0].why == "local reason" and mine[0].origin == ""


def test_a_missing_shared_file_is_a_clear_error(repo: Repo) -> None:
    repo.configure('extends = ["rules/shared.toml"]\n' + NO_RUFF)
    with pytest.raises(ConfigError, match="找不到"):
        load_config(repo.root)


def test_shared_files_only_carry_rules(repo: Repo) -> None:
    repo.write("shared.toml", "[rules]\ncomment_ban = false\n")
    repo.configure('extends = ["shared.toml"]\n' + NO_RUFF)
    with pytest.raises(ConfigError, match="未知字段"):
        load_config(repo.root)


def test_rule_ban_shared_writes_the_shared_file_and_wires_extends(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(NO_RUFF)
    assert cli(repo, "rule", "ban", "os.system", "--why", "shell", "--instead", "subprocess", "--bad", "import os\nos.system('x')", "--shared", "rules/shared.toml") == 0
    assert 'api = "os.system"' in (repo.root / "rules/shared.toml").read_text(encoding="utf-8")
    text = (repo.root / "engine.toml").read_text(encoding="utf-8")
    assert 'extends = ["rules/shared.toml"]' in text and text.index("extends") < text.index("[ruff]")
    assert cli(repo, "rule", "ban", "pickle", "--why", "unsafe", "--instead", "json", "--shared", "rules/shared.toml") == 0
    assert (repo.root / "engine.toml").read_text(encoding="utf-8").count("rules/shared.toml") == 1
    assert [item.origin for item in load_config(repo.root).banned] == ["rules/shared.toml"] * 2
    assert cli(repo, "rule", "ban", "x.y", "--why", "a", "--instead", "b", "--shared", "preset:test-integrity") == 2


def test_boundary_cli_recognizes_existing_scopes_across_sources(repo: Repo) -> None:
    path = repo.configure()
    args = ("rule", "boundary", "app.ui", "--why", "layers", "--instead", "service")
    assert cli(repo, *args, "--forbid", "app.db", "--forbid", "app.io", "--shared", "rules.toml") == 0
    before = path.read_bytes()
    assert cli(repo, *args, "--forbid", "app.io", "--forbid", "app.db") == 0
    assert path.read_bytes() == before
    assert cli(repo, *args, "--forbid", "app.io") == 0
    after = path.read_bytes()
    assert cli(repo, *args, "--forbid", "app.io") == 0
    assert path.read_bytes() == after
    assert len(load_config(repo.root).boundaries) == 2


def test_shared_guidance_respects_source_order_and_local_overrides(repo: Repo) -> None:
    guidance = '[[guidance]]\nrule = "ruff:F401"\ninstead = "{}"\n'
    for name in ("first", "second"):
        repo.write(f"{name}.toml", guidance.format(name))
    for first, second in (("first", "second"), ("second", "first")):
        text = f'extends = ["{first}.toml", "{second}.toml"]\n'
        repo.configure(text)
        assert [item.instead for item in load_config(repo.root).guidance] == [first]
        repo.configure(text + guidance.format("local"))
        assert [item.instead for item in load_config(repo.root).guidance] == ["local"]


@pytest.mark.parametrize("name", ["", "nested/manifest", "test integrity"])
def test_preset_reference_requires_a_packaged_name(repo: Repo, name: str) -> None:
    repo.configure(f'extends = ["preset:{name}"]\n')
    with pytest.raises(ConfigError, match="内置预设名称"):
        load_config(repo.root)


def test_the_rules_table_shows_where_a_rule_comes_from(repo: Repo) -> None:
    repo.configure('extends = ["preset:test-integrity"]\n' + NO_RUFF)
    rows = {row.rule: row for row in rules_table.build(load_config(repo.root))}
    assert rows["banned:pytest.mark.skip"].origin == "共享：preset:test-integrity"


def test_doctor_warns_about_a_shared_file_outside_the_repo(
    repo: Repo,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    outside = tmp_path_factory.mktemp("elsewhere") / "shared.toml"
    outside.write_text('[[banned]]\napi = "os.system"\nwhy = "a"\ninstead = "b"\n', encoding="utf-8")
    repo.configure(f'extends = ["{outside}"]\n' + NO_RUFF)
    assert any("在仓库之外" in line for line in doctor.shared_warnings(load_config(repo.root)))


def test_a_changed_shared_file_may_grow_the_baseline_but_a_plain_change_may_not(repo: Repo) -> None:
    repo.write("shared.toml", '[[banned]]\napi = "os.system"\nwhy = "shell"\ninstead = "subprocess"\n')
    repo.write("a.py", "import os\nos.system('x')\n")
    repo.configure('extends = ["shared.toml"]\n' + NO_RUFF)
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()
    repo.git("checkout", "-q", "-b", "feature")
    repo.write("shared.toml", '[[banned]]\napi = "os.system"\nwhy = "shell"\ninstead = "subprocess"\n\n[[banned]]\napi = "os.popen"\nwhy = "shell"\ninstead = "subprocess"\n')
    repo.write("a.py", "import os\nos.system('x')\nos.popen('y')\n")
    cli(repo, "baseline", "--rule", "banned:os.popen")
    repo.commit_all("shared rules grew")
    assert run_guard(repo.root, "main")[0]


def test_inherited_rule_scopes_are_unique(repo: Repo) -> None:
    rule = '[[banned]]\napi = "os.system"\nwhy = "shell"\ninstead = "subprocess"\n'
    repo.write("first.toml", rule + 'paths = ["a", "b"]\n')
    repo.write("second.toml", rule + 'paths = ["b/", "./a", "a"]\n')
    repo.configure('extends = ["first.toml", "second.toml"]\n' + NO_RUFF)
    rules = load_config(repo.root).banned
    assert len(rules) == 1 and rules[0].origin == "first.toml"


def test_append_shared_preserves_final_multiline_extends_entry(repo: Repo) -> None:
    repo.configure('extends = [\n    "preset:test-integrity"]\n' + NO_RUFF)
    assert cli(repo, "rule", "ban", "os.system", "--why", "shell", "--instead", "subprocess", "--shared", "shared.toml") == 0
    text = (repo.root / "engine.toml").read_text(encoding="utf-8")
    assert text.count("preset:test-integrity") == 1
    assert text.count("shared.toml") == 1


@pytest.mark.parametrize("quote", ['"""', "'''"])
def test_shared_rule_preserves_multiline_example_with_extends_text(repo: Repo, quote: str) -> None:
    example = '\nextends = ["a"]\n[not_a_table]\n'
    path = repo.configure(NO_RUFF + f'[[banned]]\napi = "eval"\nwhy = "dynamic"\ninstead = "parse"\nbad = {quote}{example}{quote}\n')
    original = path.read_text(encoding="utf-8")
    assert cli(repo, "rule", "ban", "os.system", "--why", "shell", "--instead", "subprocess", "--shared", "shared.toml") == 0
    config = load_config(repo.root)
    assert config.extends == ("shared.toml",)
    assert original in path.read_text(encoding="utf-8")
    assert next(item.bad for item in config.banned if item.api == "eval") == example[1:]


@pytest.mark.parametrize("key", ["  extends", "\t'extends'", '  "extends"'])
def test_shared_rule_extends_existing_indented_key(repo: Repo, key: str) -> None:
    path = repo.configure('languages = ["python"]\n' + f'{key} = ["preset:test-integrity"]\n' + NO_RUFF)
    assert cli(repo, "rule", "ban", "os.system", "--why", "shell", "--instead", "subprocess", "--shared", "shared.toml") == 0
    assert load_config(repo.root).extends == ("preset:test-integrity", "shared.toml")
    assert f'{key} = ' in path.read_text(encoding="utf-8")


def test_shared_rule_inserts_extends_after_config_without_newline(repo: Repo) -> None:
    path = repo.configure('languages = ["python"]')
    assert cli(repo, "rule", "ban", "os.system", "--why", "shell", "--instead", "subprocess", "--shared", "shared.toml") == 0
    assert load_config(repo.root).extends == ("shared.toml",)
    assert path.read_text(encoding="utf-8").startswith('languages = ["python"]\nextends = ')
