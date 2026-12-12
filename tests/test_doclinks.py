from __future__ import annotations

import json

import pytest

from conftest import Repo
from vibe_engine import hook
from vibe_engine.checks import doclinks
from vibe_engine.cli import main
from vibe_engine.config import load_config
from vibe_engine.loosening import diff

DOCS = '[docs]\nenabled = true\npaths = ["guide", "README.md"]\n'


def cli(repo: Repo, *args: str) -> int:
    return main([args[0], "--root", str(repo.root), *args[1:]])


def test_markdown_links_are_checked_independently_of_source_paths(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure('paths = ["src"]\n[ruff]\nenabled = false\n' + DOCS)
    repo.write("assets/图 file(1).png", "image")
    repo.write("guide/topic.md", "# Topic\n")
    repo.write("outside.md", "[broken](outside-target.md)\n")
    repo.write("guide/sample.md", """\
    [other](topic.md?view=source#topic) ![image](<../assets/图 file(1).png>)
    [dir](../assets/) [encoded](../assets/%E5%9B%BE%20file%281%29.png)
    [wrong](no.md) ![missing](missing.png)
    [ref]: missing-ref.md "title"
    [ref]
    `example [ignore](ignore.md)` [ref-style][ref]
    [external](https://example.org/file) [network](//example.org/file) [anchor](#hello)
    [route](/generated-page/) [template]({{base}}/path) [mailto](mailto:example@example.org)
    <!-- [not rendered](comment.md) -->
    > ```md
    > [example](quoted.md)
    > ```
    ~~~md
    [example](fenced.md)
    ~~~
    """)
    assert cli(repo, "check", "--format", "json") == 1
    result = json.loads(capsys.readouterr().out)
    assert [(v["path"], v["line"], v["rule"]) for v in result["violations"]] == [
        ("guide/sample.md", 3, "docs:link"),
        ("guide/sample.md", 3, "docs:link"),
        ("guide/sample.md", 4, "docs:link"),
    ]


def test_root_links_fix_only_unique_targets_and_keep_original_layout(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(DOCS + 'absolute = "ban"\n')
    repo.write("asset one.png", "image")
    repo.write("guide/local.md", "# Local\n")
    repo.write("ambiguous.md", "root")
    repo.write("guide/ambiguous.md", "guide")
    doc = repo.write("guide/sub/topic.md", "")
    source = b'[one](/asset%20one.png?raw=1#x "title") [two](/local.md)\r\n[ambiguous](/ambiguous.md) [route](/app/)\r\n[ref]: /local.md\r\n'
    doc.write_bytes(source)
    assert cli(repo, "fix", "--rule", "docs:absolute-link", "--dry-run") == 0
    preview = capsys.readouterr().out
    assert "../../asset%20one.png?raw=1#x" in preview
    assert doc.read_bytes() == source
    assert cli(repo, "fix", "--rule", "docs:absolute-link") == 1
    assert doc.read_bytes() == source.replace(b"/asset%20one.png", b"../../asset%20one.png").replace(b"/local.md", b"../local.md")
    capsys.readouterr()
    assert cli(repo, "check", "--verbose") == 1
    output = capsys.readouterr().out
    assert "多个候选" in output
    assert "`/app/` 找不到仓内目标" in output


def test_snapshot_checks_index_and_ignores_worktree_artifacts(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(DOCS)
    repo.write(".gitignore", "/generated.md\n")
    repo.write("README.md", "[target](target.txt)\n")
    repo.write("target.txt", "kept\n")
    repo.commit_all()
    repo.git("rm", "target.txt")
    repo.write("target.txt", "untracked replacement\n")
    assert cli(repo, "check", "--gate", "commit", "--verbose") == 1
    assert "README.md:1 [docs:link]" in capsys.readouterr().out
    repo.git("add", "target.txt")
    repo.write("generated.md", "local build\n")
    repo.write("README.md", "[generated](generated.md)\n")
    repo.git("add", "README.md")
    assert cli(repo, "check", "--gate", "commit") == 1
    assert "`generated.md` 找不到" in capsys.readouterr().out


def test_guard_tracks_docs_baseline_and_settings(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(DOCS)
    repo.write("README.md", "[missing](missing.md)\n")
    assert cli(repo, "baseline", "--rule", "docs:") == 0
    capsys.readouterr()
    repo.commit_all()
    repo.write("README.md", "[missing](missing.md)\n[another](another.md)\n")
    assert cli(repo, "baseline", "--rule", "docs:") == 0
    capsys.readouterr()
    assert cli(repo, "guard", "--base", "HEAD") == 1
    assert "[docs:link]" in capsys.readouterr().out
    config = repo.configure(DOCS + 'absolute = "ban"\n')
    before = load_config(repo.root)
    config.write_text('[docs]\nenabled = true\npaths = ["README.md"]\nexclude = ["README.md"]\n', encoding="utf-8")
    assert set(diff(before, load_config(repo.root))) == {
        "docs.absolute relaxed to resolve", "docs.paths no longer covers guide", "docs.exclude added README.md",
    }


def test_only_stop_hook_repairs_new_root_links_if_autofix_is_enabled(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(DOCS + '[hook]\nautofix = true\n')
    repo.write("guide/target.md", "# Target\n")
    assert cli(repo, "baseline") == 0
    repo.commit_all()
    session = {"cwd": str(repo.root), "session_id": "docs-autofix"}
    assert hook.prompt(json.dumps(session)) == 0
    doc = repo.write("README.md", "[link](/target.md#target)\n")
    edit = {**session, "tool_input": {"file_path": str(doc)}}
    assert hook.edit(json.dumps(edit)) == 0
    assert doc.read_text() == "[link](/target.md#target)\n"
    assert hook.stop(json.dumps(session)) == 0
    assert doc.read_text() == "[link](guide/target.md#target)\n"
    assert "docs:absolute-link" not in capsys.readouterr().err


def test_deeper_block_quote_cannot_close_a_fenced_block(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(DOCS)
    repo.write("README.md", "```md\n> ```\n[hidden](missing-a.md)\n```\n"
               "> ```md\n> > ```\n> [hidden](missing-b.md)\n> ```\n[visible](missing-c.md)\n")
    assert cli(repo, "check") == 1
    output = capsys.readouterr().out
    assert "missing-c.md" in output
    assert "missing-a.md" not in output and "missing-b.md" not in output


@pytest.mark.parametrize("source, expected", [
    ("10. Example:\n\n    ```md\n[code](ignored.md)\n    ```\n\n[after](missing.md)\n", [(7, "missing.md")]),
    ("[![Alt](./missing.png)](./ok.md)\n[![Alt](./also-missing.png)](./missing.md)\n",
     [(1, "./missing.png"), (2, "./also-missing.png"), (2, "./missing.md")]),
    ("[multi\nline](missing.md)\n[not\n \na link](ignored.md)\n", [(2, "missing.md")]),
    (r"\\`code` [broken](missing.md) `end`", [(1, "missing.md")]),
    (r"\\\\`[hidden](ignored.md)` [broken](missing.md)", [(1, "missing.md")]),
    (r"\`[visible](missing.md) `end`", [(1, "missing.md")]),
])
def test_markdown_link_scanning_keeps_target_positions(repo: Repo, source: str, expected: list[tuple[int, str]]) -> None:
    repo.configure(DOCS)
    repo.write("guide/ok.md", "# OK\n")
    repo.write("guide/sample.md", source)
    found, errors, _ = doclinks.check(load_config(repo.root))
    assert errors == []
    assert [(item.line, item.fingerprint) for item in found] == expected
