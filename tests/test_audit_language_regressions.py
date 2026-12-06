from __future__ import annotations

import json
import sys

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import jsresolve, rules_verify
from vibe_engine.config import IMPORT_CYCLE, load_config
from vibe_engine.runner import collect


def findings(repo: Repo) -> list[tuple[str, str, int]]:
    violations, errors, _ = collect(load_config(repo.root))
    assert errors == []
    return sorted((item.rule, item.path, item.line) for item in violations)


def js_boundary(source: str, forbidden: str) -> str:
    return (
        '[[boundary]]\nlang = "js"\n'
        f'source = "{source}"\nforbidden = ["{forbidden}"]\n'
        'why = "keep layers separate"\ninstead = "use the public interface"\n'
    )


def python_ban(api: str) -> str:
    return f'[[banned]]\napi = "{api}"\nwhy = "avoid this dependency"\ninstead = "use the supported interface"\n'


def test_bom_python_keeps_headers_and_participates_in_ast_checks(repo: Repo) -> None:
    repo.configure(
        NO_RUFF + '[rules]\nimport_cycles = "on"\n' + python_ban("eval")
        + '[[boundary]]\nsource = "app"\nforbidden = ["service"]\nwhy = "layering"\ninstead = "use a port"\n'
    )
    repo.write("app.py", '﻿#!/usr/bin/env python3\n# coding: utf-8\nimport service\neval("1")\n')
    repo.write("service.py", '﻿# coding: utf-8\nimport app\n')
    assert findings(repo) == sorted([
        ("banned:eval", "app.py", 4), ("boundary:app", "app.py", 3),
        (IMPORT_CYCLE, "app.py", 3), (IMPORT_CYCLE, "service.py", 2),
    ])


def test_bom_shell_preserves_the_shebang_exemption(repo: Repo) -> None:
    repo.configure('languages = ["shell"]\n[shellcheck]\nenabled = false\n')
    repo.write("script.sh", "﻿#!/bin/sh\necho hi # body prose\n")
    assert findings(repo) == [("engine:comment-ban", "script.sh", 2)]


def test_bom_tsconfig_and_workspace_manifest_are_both_resolved(repo: Repo) -> None:
    repo.configure('languages = ["js"]\n' + js_boundary("@app/core", "packages/ui/internal"))
    repo.write("packages/core/package.json", '﻿{"name":"@app/core"}\n')
    repo.write("tsconfig.json", '﻿{"compilerOptions":{"paths":{"@internal/*":["packages/ui/internal/*"]}}}\n')
    repo.write("packages/core/app.ts", 'import "@internal/private";\nimport "./safe";\n')
    repo.write("packages/ui/internal/private.ts", "export {};\n")
    assert findings(repo) == [("boundary:@app/core", "packages/core/app.ts", 1)]


@pytest.mark.parametrize("base_url", [False, True], ids=["paths-without-base-url", "bare-with-base-url"])
def test_ts_js_extension_substitution_feeds_boundaries_and_graph(repo: Repo, base_url: bool) -> None:
    repo.configure('languages = ["js"]\n[rules]\nimport_cycles = "on"\n' + js_boundary("src/app", "src/forbidden"))
    options = {"baseUrl": "src"} if base_url else {"paths": {"forbidden/*": ["src/forbidden/*"]}}
    repo.write("tsconfig.json", json.dumps({"compilerOptions": options}))
    substitutions = [
        ("plain.js", "plain.ts"), ("view.js", "view.tsx"), ("other.jsx", "other.tsx"),
        ("esm.mjs", "esm.mts"), ("common.cjs", "common.cts"), ("types.js", "types.d.ts"),
        ("esm-types.mjs", "esm-types.d.mts"), ("common-types.cjs", "common-types.d.cts"),
    ]
    source = "src/app/main.ts"
    repo.write(source, "".join(f'import "forbidden/{spec}";\n' for spec, _ in substitutions))
    for _, target in substitutions:
        repo.write(f"src/forbidden/{target}", 'import "../app/main";\n' if target == "plain.ts" else "export {};\n")
    config = load_config(repo.root)
    result = findings(repo)
    assert [hit for hit in result if hit[0] == "boundary:src/app"] == [
        ("boundary:src/app", source, line) for line in range(1, len(substitutions) + 1)
    ]
    assert (IMPORT_CYCLE, source, 1) in result
    resolver = jsresolve.Resolver(config)
    if base_url:
        assert resolver.targets("forbidden/missing.js", source) == []
    assert resolver.targets("unmapped/plain.js", source) == []


def test_workspace_subpaths_resolve_relative_imports_and_rule_examples(repo: Repo) -> None:
    repo.configure(
        'languages = ["js"]\n' + js_boundary("@app/core/domain", "@app/ui/internal")
        + "bad = 'import \"../../ui/internal/widget.js\";'\ngood = 'import \"../../ui/public/widget.js\";'\n"
    )
    for package in ("core", "ui"):
        repo.write(f"packages/{package}/package.json", json.dumps({"name": f"@app/{package}"}))
    repo.write("packages/ui/internal/widget.ts", "export {};\n")
    repo.write("packages/ui/public/widget.ts", "export {};\n")
    repo.write("packages/core/domain/use.ts", 'import "../../ui/internal/widget.js";\nimport "../../ui/public/widget.js";\n')
    repo.write("packages/core/domain-sibling/use.ts", 'import "@app/ui/internal/widget.js";\n')
    assert findings(repo) == [("boundary:@app/core/domain", "packages/core/domain/use.ts", 1)]
    config = load_config(repo.root)
    assert rules_verify.verify_rule(config, config.boundaries[0]) == []


def test_js_banned_named_reexports_match_original_name_and_source(repo: Repo) -> None:
    repo.configure(
        'languages = ["js"]\n[[banned]]\nlang = "js"\nimport = "pkg"\nnames = ["bad"]\nwhy = "avoid this API"\ninstead = "use good"\n'
    )
    repo.write("example.ts", '''\
        export { bad } from "pkg";
        export { bad as ok } from "pkg";
        export { bad as sub } from "pkg/sub";
        export { good } from "pkg";
        export { good as bad } from "pkg";
        export { bad as other } from "pkg-other";
        const bad = 1;
        export { bad as local };
        import { bad as original } from "pkg";
        ''')
    assert findings(repo) == [("banned:pkg.bad", "example.ts", row) for row in (1, 2, 3, 9)]


def test_python_banned_matches_builtin_qualification_and_preserves_shadowing(repo: Repo) -> None:
    repo.configure(NO_RUFF + python_ban("eval") + python_ban("builtins.eval"))
    repo.write("example.py", '''\
        import builtins as std
        from builtins import eval as run
        std.eval("1")
        run("1")
        eval("1")
        def local(eval):
            return eval("1")
        ''')
    assert findings(repo) == sorted(
        [("banned:eval", "example.py", row) for row in (2, 3, 4, 5)]
        + [("banned:builtins.eval", "example.py", row) for row in (2, 3, 4)]
    )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameters require Python 3.12")
def test_python_banned_visits_type_parameter_bounds_and_constraints(repo: Repo) -> None:
    repo.configure(NO_RUFF + python_ban("os.PathLike"))
    repo.write("generics.py", '''\
        import os
        def call[T: os.PathLike](): ...
        async def load[T: os.PathLike](): ...
        class Item[T: (str, os.PathLike)]: ...
        type Alias[T: os.PathLike] = list[T]
        class Safe[T: str]: ...
        ''')
    assert findings(repo) == [("banned:os.PathLike", "generics.py", row) for row in (2, 3, 4, 5)]


@pytest.mark.skipif(sys.version_info < (3, 13), reason="type parameter defaults require Python 3.13")
def test_python_banned_visits_type_parameter_defaults(repo: Repo) -> None:
    repo.configure(NO_RUFF + python_ban("os.PathLike"))
    repo.write("generics.py", "import os\ndef f[T = os.PathLike](): ...\nclass C[T = os.PathLike]: ...\ntype A[T = os.PathLike] = T\n")
    assert findings(repo) == [("banned:os.PathLike", "generics.py", row) for row in (2, 3, 4)]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="comprehension inlining requires Python 3.12")
def test_inlined_comprehension_shadows_each_target_only_after_its_iterable(repo: Repo) -> None:
    repo.configure(NO_RUFF + python_ban("os.listdir"))
    repo.write("example.py", '''\
        import os
        a = [os for x in [1] for os in os.listdir(".")]
        b = [os.listdir(".") for os in values for x in os.listdir(".") if os.listdir(".")]
        def run():
            import os
            return {os for x in [1] for os in os.listdir(".")}
        ''')
    assert findings(repo) == [("banned:os.listdir", "example.py", row) for row in (2, 6)]


def test_type_comments_allow_quoted_hashes_but_not_trailing_comments(repo: Repo) -> None:
    repo.configure()
    repo.write("example.py", '''\
        x = 1  # type: int  # TODO: bypass
        y = 1  # type: int
        z = "#"  # type: Literal["#"]
        def ok(x, y):  # type: (int, str) -> None
            pass
        def bad(x):  # type: (int) -> None  # TODO: bypass
            pass
        ''')
    assert findings(repo) == [("engine:comment-ban", "example.py", row) for row in (1, 6)]


@pytest.mark.parametrize("external", [False, True], ids=["in-repo", "outside-repo"])
def test_ruff_preserves_tracked_symlink_paths(repo: Repo, external: bool) -> None:
    repo.configure('[ruff]\nselect = ["F401"]\n')
    if external:
        target = repo.root.parent / f"{repo.root.name}-target.py"
        target.write_text("import os\n", encoding="utf-8")
    else:
        target = repo.write("target.py", "import os\n")
    (repo.root / "linked.py").symlink_to(target if external else target.name)
    repo.git("init")
    repo.git("add", "linked.py")
    assert repo.git("ls-files", "linked.py") == "linked.py"
    expected = [("ruff:F401", "linked.py", 1)]
    if not external:
        expected.append(("ruff:F401", "target.py", 1))
    assert findings(repo) == expected
