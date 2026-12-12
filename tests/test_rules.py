from __future__ import annotations

import ast

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine.messages import tr
from vibe_engine.checks import banned, comments
from vibe_engine.config import ConfigError, load_config
from vibe_engine.model import Violation
from vibe_engine.runner import collect, collect_full, run_check

BAN_SLEEP = NO_RUFF + '[[banned]]\napi = "time.sleep"\nwhy = "sleeping hides races"\ninstead = "use wait_until"\n'
UI_BOUNDARY = (
    'source_roots = ["src"]\n'
    + NO_RUFF
    + '[[boundary]]\nsource = "app.ui"\nforbidden = ["app.db"]\n'
    + 'why = "views must not know the schema"\ninstead = "go through app.services"\n'
)


def violations_in(repo: Repo) -> list[Violation]:
    violations, errors, _ = collect(load_config(repo.root))
    assert errors == []
    return violations


def found(repo: Repo) -> list[tuple[str, str, int]]:
    return [(violation.rule, violation.path, violation.line) for violation in violations_in(repo)]


def test_comment_is_flagged_but_docstrings_strings_and_directives_are_not(repo: Repo) -> None:
    repo.configure()
    repo.write(
        "a.py",
        '''\
        #!/usr/bin/env python
        """Docstring with a # inside."""
        value = "#not a comment"
        count = 1  # explains the obvious
        items = []  # type: list[int]
        ''',
    )
    assert found(repo) == [("engine:comment-ban", "a.py", 4)]


def test_suppressions_are_reported_as_their_own_rule(repo: Repo) -> None:
    repo.configure()
    repo.write("a.py", "import os  # noqa: F401\nx: int = 'a'  # type: ignore[assignment]\n")
    assert found(repo) == [("engine:no-suppression", "a.py", 1), ("engine:no-suppression", "a.py", 2)]


@pytest.mark.parametrize("text,expected", [
    ("# coding: utf-8\n", []),
    ("#!/usr/bin/env python\n# -*- coding: utf-8 -*-\n", []),
    ("\n# vim: set fileencoding=utf-8 :\n", []),
    ("value = 1\n# coding: utf-8\n", [(comments.COMMENT_BAN, "a.py", 2)]),
    ("# decoding: 说明\n", [(comments.COMMENT_BAN, "a.py", 1)]),
    ("# coding: utf-8 # noqa\n", [(comments.NO_SUPPRESSION, "a.py", 1)]),
    ("x = 1  # coding: utf-8\n", [(comments.COMMENT_BAN, "a.py", 1)]),
])
def test_encoding_header_is_limited_to_valid_declarations(
    repo: Repo,
    text: str,
    expected: list[tuple[str, str, int]],
) -> None:
    repo.configure()
    repo.write("a.py", text)
    assert found(repo) == expected


def test_allow_patterns_and_toggles(repo: Repo) -> None:
    repo.write("a.py", "# Copyright Example Corp\nx = 1  # stray\ny = 2  # noqa\n")
    repo.configure('[rules]\nallow_comment_patterns = ["Copyright"]\n' + NO_RUFF)
    assert found(repo) == [("engine:comment-ban", "a.py", 2), ("engine:no-suppression", "a.py", 3)]
    repo.configure("[rules]\ncomment_ban = false\nno_suppression = false\n" + NO_RUFF)
    assert found(repo) == []


def test_unparseable_file_is_reported_and_still_gets_comment_checks(repo: Repo) -> None:
    repo.configure()
    repo.write("a.py", "x = 1  # stray\ndef broken(:\n")
    collected = collect_full(load_config(repo.root))
    assert [(violation.rule, violation.line) for violation in collected.violations] == [("engine:comment-ban", 1)]
    assert collected.errors == [] and len(collected.notices) == 1 and "a.py" in collected.notices[0]


def test_a_truly_broken_file_becomes_a_ruff_violation_and_new_syntax_only_a_notice(repo: Repo) -> None:
    repo.configure("")
    repo.write("broken.py", "def broken(:\n")
    collected = collect_full(load_config(repo.root))
    assert {violation.rule for violation in collected.violations} == {"ruff:invalid-syntax"}
    assert collected.notices == []


def test_only_strictly_formed_directives_escape_the_comment_ban(repo: Repo) -> None:
    repo.configure()
    repo.write(
        "a.py",
        """\
        import x  # isort: skip
        a = []  # type: list[int]
        b = 1  # pragma: no branch
        c = 1  # pragma: quick fix, justified because the queue is slow
        d = 1  # type: this timer hack is intentional
        e = 1  # fmt: off because reasons
        """,
    )
    assert found(repo) == [("engine:comment-ban", "a.py", row) for row in (4, 5, 6)]


def test_bare_strings_count_as_comments_but_docstrings_do_not(repo: Repo) -> None:
    repo.configure()
    repo.write(
        "a.py",
        '''\
        """Module docstring."""


        def poll():
            """Function docstring."""
            "bare string used as a comment"
            value = 1
            f"formatted {value} note"
            if value:
                "nested note"
            return value


        class Thing:
            """Class docstring."""

            name = "x"
            "attribute note"
        ''',
    )
    assert found(repo) == [("engine:comment-ban", "a.py", row) for row in (6, 8, 10, 18)]


DOCSTRINGS = '''\
"""Module."""


def public():
    """Allowed."""

    def nested():
        """Not allowed."""


def _private():
    """Not allowed."""


class _Hidden:
    def method(self):
        """Not allowed."""


class Shown:
    """Allowed."""

    def __init__(self):
        """Allowed."""

    def _helper(self):
        """Not allowed."""
'''


@pytest.mark.parametrize(
    ("mode", "rows"),
    [("allow", []), ("public", [8, 12, 17, 27]), ("ban", [1, 5, 8, 12, 17, 21, 24, 27])],
)
def test_docstring_modes(repo: Repo, mode: str, rows: list[int]) -> None:
    repo.configure(f'[rules]\ndocstrings = "{mode}"\n' + NO_RUFF)
    repo.write("a.py", DOCSTRINGS)
    assert found(repo) == [("engine:docstring-ban", "a.py", row) for row in rows]


@pytest.mark.parametrize(
    ("comment", "message"),
    [
        ("# TODO: handle retries", comments.MARKER_MESSAGE),
        ("# 临时方案，后面再改", comments.MARKER_MESSAGE),
        ("# result = compute(x)", comments.DEAD_CODE_MESSAGE),
        ("# import os", comments.DEAD_CODE_MESSAGE),
        ("# explains the obvious", comments.EXPLANATION_MESSAGE),
        ("# see: docs", comments.EXPLANATION_MESSAGE),
        ("# global state", comments.EXPLANATION_MESSAGE),
    ],
)
def test_comment_message_matches_what_the_comment_is_doing(comment: str, message: str) -> None:
    assert comments.comment_message(comment) == tr(message)


def test_rule_messages_carry_the_reason_and_the_replacement(repo: Repo) -> None:
    repo.configure(BAN_SLEEP)
    repo.write("a.py", "import time\ntime.sleep(1)\n")
    assert [violation.message for violation in violations_in(repo)] == ["sleeping hides races 改用：use wait_until"]


def test_guidance_adds_the_repo_way_to_any_rule_by_longest_prefix(repo: Repo) -> None:
    repo.configure(
        '[[guidance]]\nrule = "ruff:F"\ninstead = "generic"\n'
        + '[[guidance]]\nrule = "ruff:F401"\ninstead = "delete the unused import"\n'
        + '[[guidance]]\nrule = "engine:comment-ban"\ninstead = "see docs/naming.md"\n'
    )
    repo.write("a.py", "import os\n\nx = 1  # stray\n")
    endings = {violation.rule: violation.message.rsplit("本仓做法：", 1)[-1] for violation in violations_in(repo)}
    assert endings == {"ruff:F401": "delete the unused import", "engine:comment-ban": "see docs/naming.md"}


def test_banned_api_follows_import_aliases(repo: Repo) -> None:
    repo.configure(BAN_SLEEP)
    repo.write(
        "a.py",
        """\
        import time
        import time as t
        from time import sleep as nap
        time.sleep(1)
        t.sleep(1)
        nap(1)
        """,
    )
    assert found(repo) == [("banned:time.sleep", "a.py", row) for row in (3, 4, 5, 6)]


def test_banned_api_ignores_unrelated_names(repo: Repo) -> None:
    repo.configure(BAN_SLEEP)
    repo.write(
        "a.py",
        """\
        import time


        def sleep(seconds):
            return time.monotonic() + seconds


        class Clock:
            def wait(self):
                self.time.sleep(1)
                sleep(1)
        """,
    )
    assert found(repo) == []


def test_banned_module_and_builtin_with_path_scope(repo: Repo) -> None:
    repo.configure(
        NO_RUFF
        + '[[banned]]\napi = "pickle"\nwhy = "unsafe to load"\ninstead = "use json"\n'
        + '[[banned]]\napi = "print"\nwhy = "not collected"\ninstead = "use logging"\n'
        + 'paths = ["src"]\nexcept_paths = ["src/cli"]\n'
    )
    repo.write("src/a.py", 'import pickle\npickle.loads(b"")\nprint("x")\n')
    repo.write("src/cli/main.py", 'print("allowed here")\n')
    repo.write("tools/b.py", 'print("out of scope")\n')
    assert found(repo) == [
        ("banned:pickle", "src/a.py", 1),
        ("banned:pickle", "src/a.py", 2),
        ("banned:print", "src/a.py", 3),
    ]


def test_boundary_catches_absolute_and_relative_imports(repo: Repo) -> None:
    repo.configure(UI_BOUNDARY)
    repo.write("src/app/__init__.py", "")
    repo.write("src/app/db.py", "x = 1\n")
    repo.write("src/app/services.py", "from app.db import x\n")
    repo.write("src/app/ui/__init__.py", "")
    repo.write(
        "src/app/ui/view.py",
        """\
        from app import db
        from ..db import x
        import app.db
        from app.services import load
        from . import widgets
        """,
    )
    assert found(repo) == [("boundary:app.ui", "src/app/ui/view.py", row) for row in (1, 2, 3)]


def test_ruff_findings_are_collected(repo: Repo) -> None:
    repo.configure("")
    repo.write("a.py", "import os\n")
    assert found(repo) == [("ruff:F401", "a.py", 1)]


def test_excluded_and_vendored_paths_are_skipped(repo: Repo) -> None:
    repo.configure('exclude = ["generated"]\n' + NO_RUFF)
    repo.write("generated/a.py", "x = 1  # stray\n")
    repo.write(".venv/lib/b.py", "x = 1  # stray\n")
    repo.write("kept.py", "x = 1  # stray\n")
    assert found(repo) == [("engine:comment-ban", "kept.py", 1)]


@pytest.mark.parametrize(
    "text",
    [
        "surprise = 1\n",
        '[[banned]]\napi = "time.sleep"\n',
        '[[banned]]\napi = "time.sleep"\nmessage = "old single field"\n',
        '[[banned]]\napi = "time.sleep"\nwhy = "bad"\n',
        '[[banned]]\napi = "time.sleep"\nwhy = "bad"\ninstead = " bad "\n',
        '[[banned]]\napi = "not a name"\nwhy = "w"\ninstead = "i"\n',
        '[[boundary]]\nsource = "app.ui"\nwhy = "w"\ninstead = "i"\n',
        '[[guidance]]\nrule = "F401"\ninstead = "i"\n',
        '[rules]\ndocstrings = "some"\n',
        '[[command]]\nname = "t"\nrun = "true"\ngates = ["deploy"]\n',
        "[rules]\ncomment_ban = 1\n",
    ],
)
def test_invalid_config_is_rejected(repo: Repo, text: str) -> None:
    repo.configure(text)
    with pytest.raises(ConfigError):
        load_config(repo.root)


def test_functional_python_comments_are_not_explanations(repo: Repo) -> None:
    repo.configure()
    repo.write(
        "a.py",
        """\
        # %%
        import os
        # %% [markdown]
        # region helpers
        x = 1
        # endregion
        class C:
            #: Documented attribute, picked up by Sphinx
            y = 2
        z = 3  # a real note
        """,
    )
    assert found(repo) == [("engine:comment-ban", "a.py", 2 + 8)]


@pytest.mark.parametrize("directive", ["mypy: disable-error-code=attr-defined", "mypy: strict, ignore-errors", "mypy: strict, ignore_errors = yes", "pyright: reportGeneralTypeIssues=false", "flake8: noqa"])
def test_linter_disable_directives_are_suppressions_without_comment_ban(repo: Repo, directive: str) -> None:
    repo.configure('[rules]\ncomment_ban = false\nno_suppression = true\n' + NO_RUFF)
    repo.write("a.py", f"# {directive}\nx = 1\n")
    assert [item.rule for item in violations_in(repo)] == [comments.NO_SUPPRESSION]


def test_dot_slash_source_root_preserves_boundary_matching(repo: Repo) -> None:
    repo.configure(UI_BOUNDARY.replace('"src"', '"./src"'))
    repo.write("src/app/ui/view.py", "import app.db\n")
    assert [item.rule for item in violations_in(repo)] == ["boundary:app.ui"]


def test_external_import_does_not_resolve_to_root_init(repo: Repo) -> None:
    repo.configure('[rules]\nimport_cycles = "on"\n' + NO_RUFF)
    repo.write("__init__.py", "import a\n")
    repo.write("a.py", "import os\n")
    assert violations_in(repo) == []


def test_functions_resolve_imports_later_in_enclosing_scopes(repo: Repo) -> None:
    repo.configure(BAN_SLEEP)
    repo.write("a.py", "def wait():\n    t.sleep(1)\n\nimport time as t\n")
    assert found(repo) == [("banned:time.sleep", "a.py", 2)]


def test_star_import_resolves_the_first_part_of_a_nested_api(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[[banned]]\napi = "os.path.join"\nwhy = "a"\ninstead = "b"\n')
    repo.write("a.py", "from os import *\npath.join('a', 'b')\n")
    assert found(repo) == [("banned:os.path.join", "a.py", 2)]


def test_mypy_ignore_errors_false_is_not_a_suppression(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    repo.write("a.py", "# mypy: ignore-errors=False\n# mypy: strict, ignore-errors=false\n")
    assert found(repo) == []


def test_function_named_listcomp_still_shadows_builtin(repo: Repo) -> None:
    repo.configure(NO_RUFF + '\n[[banned]]\napi = "print"\nwhy = "use structured logging"\ninstead = "use logger"\n')
    repo.write("a.py", "def listcomp(print):\n    print(1)\n")
    result = run_check(load_config(repo.root))
    assert not result.new


def test_explicit_global_import_is_resolved_inside_the_function(repo: Repo) -> None:
    repo.configure(NO_RUFF + '\n[[banned]]\napi = "os.path.join"\nwhy = "path API"\ninstead = "use pathlib"\n')
    repo.write("a.py", 'def open_file():\n    global os\n    import os\n    return os.path.join("a", "b")\n')
    result = run_check(load_config(repo.root))
    assert [(item.rule, item.line) for item in result.new] == [("banned:os.path.join", 4)]


def test_comprehension_target_shadows_an_import_only_inside_comprehension(repo: Repo) -> None:
    repo.configure(NO_RUFF + '\n[[banned]]\napi = "os.path.join"\nwhy = "path API"\ninstead = "use pathlib"\n')
    repo.write("a.py", 'def paths(objects):\n    first = [os.path.join("a", "b") for os in objects]\n    import os\n    second = [(lambda: os.path.join("a", "b")) for os in objects]\n    return first, second, os.path.join("a", "b")\n')
    result = run_check(load_config(repo.root))
    assert [(item.rule, item.line) for item in result.new] == [("banned:os.path.join", 5)]


def test_dictionary_comprehension_with_unpacking_checks_the_expression(repo: Repo) -> None:
    repo.configure(BAN_SLEEP)
    source = "import time\nresult = {time.sleep(item): None for item in items}\n"
    tree = ast.parse(source)
    comprehension = next(part for part in ast.walk(tree) if isinstance(part, ast.DictComp))
    comprehension.value = None
    findings = banned.check("a.py", tree, source.splitlines(), "", load_config(repo.root).banned, source)
    assert [(item.rule, item.line) for item in findings] == [("banned:time.sleep", 2)]



@pytest.mark.parametrize(
    ("fields", "invalid_field"),
    [
        (r'api = "mod.fn\n"', "api"),
        ('lang = "shell"\n' + r'command = "cmd\n"', "command"),
        ('lang = "js"\n' + r'import = "mod\n"', "import"),
        ('pattern = "pass"\n' + r'name = "rule\n"', "name"),
        ('lang = "js"\nimport = "mod"\n' + r'names = ["fn\n"]', "names"),
    ],
)
def test_banned_identifiers_reject_a_trailing_newline(repo: Repo, fields: str, invalid_field: str) -> None:
    repo.configure(NO_RUFF + f'[[banned]]\n{fields}\nwhy = "reason"\ninstead = "replacement"\n')
    with pytest.raises(ConfigError, match=rf"\b{invalid_field}\b"):
        load_config(repo.root)
