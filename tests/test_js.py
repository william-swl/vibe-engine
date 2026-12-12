from __future__ import annotations

import json

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine.messages import tr
from vibe_engine import jsresolve, rules_edit
from vibe_engine.checks import jscomments
from vibe_engine.checks.shared import DEAD_CODE_MESSAGE, EXPLANATION_MESSAGE, MARKER_MESSAGE
from vibe_engine.cli import main
from vibe_engine.config import BASELINE_NAME, ConfigError, load_config
from vibe_engine.guard import run_guard
from vibe_engine.model import Violation
from vibe_engine.runner import collect, run_check

JS = 'languages = ["js"]\n'


def test_root_package_entries_and_relative_imports_use_repository_paths(repo: Repo) -> None:
    repo.configure(JS)
    repo.write("package.json", json.dumps({"name": "workspace", "module": "../other/index.js", "main": "./index.js"}))
    resolver = jsresolve.Resolver(load_config(repo.root))
    assert resolver.graph_targets("workspace", "src/app.ts") == ["index.js", "index"]
    assert resolver.targets("../common.ts", "src/app.ts") == ["common.ts"]
    assert resolver.targets("./..", "app.ts") == []
    assert not jsresolve.crosses(resolver, "../other", "app.ts", "workspace")
    assert not jsresolve.crosses(resolver, "./../other", "app.ts", ".")


def violations_in(repo: Repo) -> list[Violation]:
    violations, errors, _ = collect(load_config(repo.root))
    assert errors == []
    return violations


def found(repo: Repo) -> list[tuple[str, str, int]]:
    return [(violation.rule, violation.path, violation.line) for violation in violations_in(repo)]


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def banned(block: str) -> str:
    return JS + '[[banned]]\nlang = "js"\nwhy = "bad"\ninstead = "good"\n' + block


@pytest.mark.parametrize("name", ["a.ts", "a.tsx", "a.js", "a.jsx", "a.mjs", "a.cjs", "a.mts", "a.cts"])
def test_every_extension_gets_comment_checks(repo: Repo, name: str) -> None:
    repo.configure(JS)
    repo.write(name, "const a = 1; // stray\n")
    assert found(repo) == [("engine:comment-ban", name, 1)]


def test_directives_pass_and_suppressions_are_their_own_rule(repo: Repo) -> None:
    repo.configure(JS)
    repo.write(
        "a.ts",
        """\
        /// <reference types="node" />
        // @ts-check
        /* eslint-env node */
        /* global window, document:readonly */
        // prettier-ignore
        // @vitest-environment jsdom
        const a = 1; // @ts-ignore
        // @ts-expect-error
        const b = 2; /* eslint-disable-line no-console */
        // eslint-disable-next-line
        // biome-ignore lint/style: reason
        /* istanbul ignore next */
        // a plain comment
        // @ts-check because reasons
        """,
    )
    assert found(repo) == [
        ("engine:no-suppression", "a.ts", 7),
        ("engine:no-suppression", "a.ts", 8),
        ("engine:no-suppression", "a.ts", 9),
        ("engine:no-suppression", "a.ts", 10),
        ("engine:no-suppression", "a.ts", 11),
        ("engine:no-suppression", "a.ts", 12),
        ("engine:comment-ban", "a.ts", 13),
        ("engine:comment-ban", "a.ts", 14),
    ]


def test_hashbang_is_not_a_comment_and_jsx_comments_are(repo: Repo) -> None:
    repo.configure(JS)
    repo.write("a.ts", "#!/usr/bin/env node\nconst a = 1;\n")
    repo.write("b.tsx", "export const C = () => (\n  <div>\n    {/* jsx comment */}\n  </div>\n);\n")
    assert found(repo) == [("engine:comment-ban", "b.tsx", 3)]


def test_messages_say_what_to_do(repo: Repo) -> None:
    repo.configure(JS)
    repo.write("a.ts", "const a = 1;\n// TODO: retry\n// const old = compute(1);\n// explains the obvious\n")
    assert [violation.message for violation in violations_in(repo)] == [tr(MARKER_MESSAGE), tr(DEAD_CODE_MESSAGE), tr(EXPLANATION_MESSAGE)]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("const old = compute(1);", True),
        ("compute(1)", True),
        ("return value;", True),
        ("return the value to the caller", False),
        ("explains the obvious", False),
    ],
)
def test_dead_code_heuristic(body: str, expected: bool) -> None:
    assert jscomments.is_dead_code(body) is expected


JSDOC = """\
    /** Exported. */
    export function pub() {
      return 1;
    }

    /** Private. */
    function priv() {
      return 2;
    }

    /** Detached from anything. */

    const x = 3; /** trailing */
    """


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("allow", [("engine:comment-ban", 11), ("engine:comment-ban", 13)]),
        ("public", [("engine:docstring-ban", 6), ("engine:comment-ban", 11), ("engine:comment-ban", 13)]),
        ("ban", [("engine:docstring-ban", 1), ("engine:docstring-ban", 6), ("engine:comment-ban", 11), ("engine:comment-ban", 13)]),
    ],
)
def test_docstring_modes_for_jsdoc(repo: Repo, mode: str, expected: list[tuple[str, int]]) -> None:
    repo.configure(JS + f'[rules]\ndocstrings = "{mode}"\n')
    repo.write("a.ts", JSDOC)
    assert found(repo) == [(rule, "a.ts", row) for rule, row in expected]


def test_toggles_and_allowed_patterns(repo: Repo) -> None:
    repo.write("a.ts", "// Copyright Example\nconst a = 1; // stray\nconst b = 2; // @ts-ignore\n")
    repo.configure(JS + '[rules]\nallow_comment_patterns = ["Copyright"]\n')
    assert found(repo) == [("engine:comment-ban", "a.ts", 2), ("engine:no-suppression", "a.ts", 3)]
    repo.configure(JS + "[rules]\ncomment_ban = false\nno_suppression = false\n")
    assert found(repo) == []


def test_banned_import_covers_every_import_form_and_subpaths(repo: Repo) -> None:
    repo.configure(banned('import = "lodash"\n'))
    repo.write(
        "a.ts",
        """\
        import _ from "lodash";
        import { get } from "lodash/fp";
        import type { Foo } from "lodash";
        import "lodash";
        import * as all from "lodash";
        export { x } from "lodash";
        const a = require("lodash");
        const b = await import("lodash");
        import other from "lodash-es";
        const c = require(name);
        """,
    )
    assert found(repo) == [("banned:lodash", "a.ts", row) for row in range(1, 9)]


def test_banned_import_names_only_hit_the_listed_specifiers(repo: Repo) -> None:
    repo.configure(banned('import = "react"\nnames = ["useEffect", "useLayoutEffect"]\n'))
    repo.write(
        "a.tsx",
        """\
        import React, { useEffect, useState } from "react";
        import { useLayoutEffect as layout } from "react";
        import { useEffect as other } from "preact";
        import { useState as state } from "react";
        """,
    )
    assert found(repo) == [("banned:react.useEffect", "a.tsx", 1), ("banned:react.useLayoutEffect", "a.tsx", 2)]


def test_banned_call_and_pattern_in_every_language_variant(repo: Repo) -> None:
    repo.configure(
        banned('call = "setTimeout"\n')
        + '[[banned]]\nlang = "js"\npattern = "new Date()"\nname = "bare-date"\nwhy = "untestable"\ninstead = "inject a clock"\n'
        + '[[banned]]\nlang = "js"\ncall = "console.log"\nwhy = "noisy"\ninstead = "use the logger"\npaths = ["src"]\nexcept_paths = ["src/dev"]\n'
    )
    repo.write("src/a.ts", "setTimeout(f, 1);\nwindow.setTimeout(f, 1);\nconst d = new Date();\nconsole.log(1);\n")
    repo.write("src/b.tsx", "const x = <div onClick={() => setTimeout(f, 1)} />;\n")
    repo.write("src/c.js", "setTimeout(f, 1);\nconst d = new Date();\n")
    repo.write("src/dev/d.ts", "console.log(1);\n")
    repo.write("tools/e.ts", "console.log(1);\n")
    assert found(repo) == [
        ("banned:setTimeout", "src/a.ts", 1),
        ("banned:bare-date", "src/a.ts", 3),
        ("banned:console.log", "src/a.ts", 4),
        ("banned:setTimeout", "src/b.tsx", 1),
        ("banned:setTimeout", "src/c.js", 1),
        ("banned:bare-date", "src/c.js", 2),
    ]


def boundary(source: str, forbidden: list[str]) -> str:
    quoted = ", ".join(json.dumps(item) for item in forbidden)
    return JS + f'[[boundary]]\nlang = "js"\nsource = "{source}"\nforbidden = [{quoted}]\nwhy = "layering"\ninstead = "go through packages/api-client"\n'


def workspace(repo: Repo) -> None:
    repo.write("apps/web/package.json", '{"name": "@acme/web"}')
    repo.write("apps/api/package.json", '{"name": "@acme/api"}')
    repo.write("packages/db/package.json", '{"name": "@acme/db"}')
    repo.write("packages/db/index.ts", "export const db = 1;\n")
    repo.write("apps/api/src/server.ts", "export const server = 1;\n")
    repo.write("apps/web/src/shared.ts", "export const shared = 1;\n")


def test_boundary_resolves_relative_imports_workspace_names_and_forbidden_packages(repo: Repo) -> None:
    workspace(repo)
    repo.configure(boundary("apps/web", ["apps/api", "packages/db", "lodash"]))
    repo.write(
        "apps/web/src/page.ts",
        """\
        import { server } from "../../api/src/server";
        import { db } from "@acme/db";
        import { more } from "@acme/db/sub/path";
        import { get } from "lodash/fp";
        import { shared } from "./shared";
        import { api } from "@acme/api";
        import { ok } from "react";
        """,
    )
    repo.write("apps/api/src/other.ts", 'import { db } from "@acme/db";\n')
    assert found(repo) == [("boundary:apps/web", "apps/web/src/page.ts", row) for row in (1, 2, 3, 4, 6)]


def test_boundary_accepts_a_workspace_package_name_as_the_source(repo: Repo) -> None:
    workspace(repo)
    repo.configure(boundary("@acme/web", ["@acme/db"]))
    repo.write("apps/web/src/page.ts", 'import { db } from "../../../packages/db";\n')
    repo.write("apps/api/src/other.ts", 'import { db } from "@acme/db";\n')
    assert found(repo) == [("boundary:@acme/web", "apps/web/src/page.ts", 1)]


def test_boundary_follows_tsconfig_path_aliases_with_comments_and_extends(repo: Repo) -> None:
    workspace(repo)
    repo.write("tsconfig.base.json", '{\n  // shared\n  "compilerOptions": {"baseUrl": ".", "paths": {"@db/*": ["packages/db/*"],},},\n}\n')
    repo.write("apps/web/tsconfig.json", '{"extends": "../../tsconfig.base.json"}')
    repo.write("apps/web/src/page.ts", 'import { db } from "@db/index";\nimport { shared } from "./shared";\n')
    repo.configure(boundary("apps/web", ["packages/db"]))
    assert found(repo) == [("boundary:apps/web", "apps/web/src/page.ts", 1)]

    repo.write("apps/api/tsconfig.json", '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}')
    repo.write("apps/api/src/internal/x.ts", "export const x = 1;\n")
    repo.write("apps/api/src/own.ts", 'import { x } from "@/internal/x";\nimport { s } from "@/server";\n')
    repo.configure(boundary("apps/api/src", ["apps/api/src/internal"]))
    assert found(repo) == [("boundary:apps/api/src", "apps/api/src/own.ts", 1)]


def test_boundary_covers_require_dynamic_and_export_from(repo: Repo) -> None:
    workspace(repo)
    repo.configure(boundary("apps/web", ["packages/db"]))
    repo.write(
        "apps/web/src/page.ts",
        'const a = require("@acme/db");\nconst b = await import("@acme/db");\nexport * from "@acme/db";\nimport type { T } from "@acme/db";\n',
    )
    assert found(repo) == [("boundary:apps/web", "apps/web/src/page.ts", row) for row in (1, 2, 3, 4)]


def test_jsonc_loader_handles_comments_trailing_commas_and_strings() -> None:
    text = '{\n  "a": "// not a comment", /* gone */ "b": [1, 2,], // tail\n}\n'
    assert jsresolve.loads_jsonc(text) == {"a": "// not a comment", "b": [1, 2]}


def test_generated_and_vendored_files_are_skipped(repo: Repo) -> None:
    repo.configure(JS)
    for name in ("dist/a.js", "node_modules/x/a.js", ".next/a.js", "coverage/a.js", "src/a.min.js"):
        repo.write(name, "const a = 1; // stray\n")
    repo.write("src/kept.js", "const a = 1; // stray\n")
    assert found(repo) == [("engine:comment-ban", "src/kept.js", 1)]


def test_syntax_errors_still_report_comments(repo: Repo) -> None:
    repo.configure(JS)
    repo.write("a.ts", "// before\nconst = ;;; function (((\n// after\n")
    assert [row for _, _, row in found(repo)] == [1, 3]


@pytest.mark.parametrize(
    "block",
    [
        '[[banned]]\nimport = "react"\nwhy = "w"\ninstead = "i"\n',
        '[[banned]]\nimport = "react"\nlang = "js"\nnames = ["not valid!"]\nwhy = "w"\ninstead = "i"\n',
        '[[banned]]\ncall = "set Timeout"\nlang = "js"\nwhy = "w"\ninstead = "i"\n',
        '[[banned]]\ncall = "setTimeout"\nlang = "js"\nnames = ["x"]\nwhy = "w"\ninstead = "i"\n',
        '[[banned]]\napi = "time.sleep"\nlang = "js"\nwhy = "w"\ninstead = "i"\n',
    ],
)
def test_invalid_js_rule_forms_are_rejected(repo: Repo, block: str) -> None:
    repo.configure(block)
    with pytest.raises(ConfigError):
        load_config(repo.root)


def test_rule_ban_cli_writes_the_js_forms(repo: Repo) -> None:
    repo.configure(JS)
    ban = ["rule", "ban", "--lang", "js", "--why", "bad", "--instead", "good"]
    assert cli(repo, *ban, "--import", "react", "--names", "useEffect", "--names", "useLayoutEffect") == 0
    assert cli(repo, *ban, "--call", "setTimeout") == 0
    assert "已存在" in rules_edit.add_banned(repo.root, None, "bad", "good", [], [], "js", call="setTimeout")
    items = load_config(repo.root).banned
    assert [(item.form, item.api, item.names) for item in items] == [
        ("import", "react", ("useEffect", "useLayoutEffect")),
        ("call", "setTimeout", ()),
    ]
    with pytest.raises(ConfigError):
        rules_edit.add_banned(repo.root, None, "bad", "good", [], [], "js", call="x", names=["y"])


def test_js_violations_go_through_the_baseline_and_record_ast_grep(repo: Repo) -> None:
    repo.configure(JS)
    repo.write("a.ts", "const a = 1; // old\n")
    assert cli(repo, "baseline") == 0
    tools = json.loads((repo.root / BASELINE_NAME).read_text(encoding="utf-8"))["tools"]
    assert "ast-grep" in tools and "shellcheck" not in tools and "ruff" not in tools
    assert run_check(load_config(repo.root)).ok
    repo.write("a.ts", "const a = 1; // old\nconst b = 2; // new\n")
    result = run_check(load_config(repo.root))
    assert not result.ok and [violation.line for violation in result.new] == [2]


def test_guard_allows_the_backlog_of_a_new_named_import_rule(repo: Repo) -> None:
    repo.configure(JS)
    repo.write("a.tsx", 'import { useEffect } from "react";\n')
    cli(repo, "baseline")
    repo.commit_all()
    cli(repo, "rule", "ban", "--lang", "js", "--import", "react", "--names", "useEffect", "--why", "bad", "--instead", "good")
    cli(repo, "baseline", "--rule", "banned:react")
    assert run_guard(repo.root, "main")[0]
    repo.commit_all("adopt rule")
    repo.write("b.tsx", 'import { useEffect } from "react";\n')
    cli(repo, "baseline", "--reset")
    assert not run_guard(repo.root, "main")[0]


def test_all_three_languages_run_together(repo: Repo) -> None:
    repo.configure(NO_RUFF + "[shellcheck]\nenabled = false\n")
    repo.write("a.py", "x = 1  # stray\n")
    repo.write("run.sh", "echo a  # stray\n")
    repo.write("a.ts", "const a = 1; // stray\n")
    assert [path for _, path, _ in found(repo)] == ["a.py", "a.ts", "run.sh"]


def test_functional_js_comments_are_not_explanations(repo: Repo) -> None:
    repo.configure(JS)
    repo.write(
        "a.ts",
        """\
        const page = () => import(/* webpackChunkName: "page" */ "./page");
        const mod = await import(/* @vite-ignore */ url);
        const input = /** @type {HTMLInputElement} */ (document.getElementById("q"));
        const widget = /** @type {Widget} */ other;
        export const x = /* #__PURE__ */ make();
        // #region helpers
        const a = 1;
        // #endregion
        """,
    )
    assert found(repo) == [("engine:comment-ban", "a.ts", 4)]


def test_require_matches_static_literals_containing_trivia(repo: Repo) -> None:
    repo.configure(banned('import = "lodash"\n'))
    repo.write("a.js", 'require ("lodash");\nrequire(/* note */ "lodash",);\nrequire("lodash" + "/fp");\n')
    assert [hit for hit in found(repo) if hit[0] == "banned:lodash"] == [("banned:lodash", "a.js", 1), ("banned:lodash", "a.js", 2)]


def test_jsonc_trailing_commas_leave_quoted_content_unchanged() -> None:
    from vibe_engine.jsresolve import loads_jsonc

    assert loads_jsonc('{"array": ["a,]", "b,}", /* comment */], "key,}": true,}') == {
        "array": ["a,]", "b,}"], "key,}": True,
    }


def test_exact_tsconfig_alias_has_precedence_over_a_wildcard(repo: Repo) -> None:
    from vibe_engine.jsresolve import Resolver

    repo.configure(NO_RUFF)
    repo.write("tsconfig.json", '{"compilerOptions":{"paths":{"lib*": ["wild/*"], "lib": ["exact"]}}}')
    assert Resolver(load_config(repo.root)).targets("lib", "source.ts") == ["exact"]


@pytest.mark.parametrize("extension", ["js", "ts", "tsx"])
def test_banned_calls_match_literal_dollar_names(repo: Repo, extension: str) -> None:
    apis = ("$FOO", "api.$GET", "app.tools.open")
    repo.configure(JS + "".join(banned(f'call = "{api}"\n')[len(JS):] for api in apis))
    path = f"a.{extension}"
    repo.write(path, """\
    $FOO(1);
    normalFn(1);
    api.$GET(1);
    api.post(1);
    app.tools.open(1);
    other.tools.open(1);
    app?.tools.open(1);
    app.tools.open?.(1);
    """)
    assert found(repo) == [("banned:$FOO", path, 1), ("banned:api.$GET", path, 3), ("banned:app.tools.open", path, 5)]


@pytest.mark.parametrize("extension", ["js", "ts", "tsx"])
@pytest.mark.parametrize("mode, comment_ban", [("allow", True), ("public", True), ("ban", False)])
def test_jsdoc_requires_an_adjacent_declaration(repo: Repo, extension: str, mode: str, comment_ban: bool) -> None:
    repo.configure(JS + f'[rules]\ndocstrings = "{mode}"\ncomment_ban = {str(comment_ban).lower()}\n')
    path = f"a.{extension}"
    source = """\
    /** Public interface. */ export function pub() {}
    /** Helper. */
    function priv() {
      /** Before an if. */
      if (ready) {
        /** Before a call. */
        doWork();
      }
      /** Before a return. */
      return 1;
    }
    /** A class. */
    class A {
      /** A field. */
      value = 1;
      /** A method. */
      run() {
        /** Before a brace. */
      }
    }
    const obj = {
      /** A property. */
      value: 1,
    };
    /**/
    const empty = 0;
    """
    declarations = [2, 12, 14, 16, 22]
    if extension != "js":
        source += "/** A type. */\ntype Value = number;\n/** An interface. */\ninterface Box { value: Value }\n"
        declarations += [27, 29]
    repo.write(path, source)
    expected = []
    if comment_ban:
        expected += [("engine:comment-ban", path, row) for row in (4, 6, 9, 18, 25)]
    if mode == "public":
        expected += [("engine:docstring-ban", path, row) for row in declarations]
    elif mode == "ban":
        expected += [("engine:docstring-ban", path, row) for row in [1, *declarations]]
    assert found(repo) == sorted(expected, key=lambda result: result[2])
