#!/bin/sh
set -eu
export VIBE_ENGINE_UI_LANG=zh

HERE="$(pwd)"
CE="$(command -v "${VIBE_ENGINE:-vibe-engine}")"
case "$CE" in
	/*) ;;
	*) CE="$HERE/$CE" ;;
esac
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

expect_fail() {
	if "$@" >"$WORK/out" 2>&1; then
		cat "$WORK/out"
		echo "应当失败但通过了：$*" >&2
		exit 1
	fi
}

expect_text() {
	grep -q -- "$1" "$2" || {
		cat "$2"
		echo "输出里没有：$1" >&2
		exit 1
	}
}

new_repo() {
	cd "$WORK"
	rm -rf repo
	mkdir repo
	cd repo
	git init -q -b main
	git config user.email t@example.com
	git config user.name t
	git config commit.gpgsign false
	printf 'x = 1\n' >a.py
	"$CE" init --agents claude --baseline >/dev/null
	"$CE" rule ban time.sleep --why "sleep hides races" --instead "use wait_until" --bad "import time
time.sleep(1)" >/dev/null
	git add -A
	git commit -q -m base
}

check_flow() {
	new_repo
	"$CE" check >/dev/null
	printf 'import time\ntime.sleep(1)\n' >b.py
	expect_fail "$CE" check
	expect_text "banned:time.sleep" "$WORK/out"
	expect_text "use wait_until" "$WORK/out"
	mkdir -p src/out
	mv b.py src/out/b.py
	expect_fail "$CE" check
	expect_text 'src/out/b.py:2.*banned:time.sleep' "$WORK/out"
	"$CE" rules verify >/dev/null
}

hook_stop() {
	new_repo
	payload="{\"cwd\":\"$WORK/repo\",\"session_id\":\"verify\",\"hook_event_name\":\"UserPromptSubmit\"}"
	printf '%s' "$payload" | "$CE" hook prompt
	printf 'import time\ntime.sleep(1)\n' >b.py
	stop="{\"cwd\":\"$WORK/repo\",\"session_id\":\"verify\",\"hook_event_name\":\"Stop\"}"
	if printf '%s' "$stop" | "$CE" hook stop >"$WORK/out" 2>&1; then
		echo "收工钩子应当拦截" >&2
		exit 1
	fi
	expect_text "banned:time.sleep" "$WORK/out"
	rm b.py
	printf '%s' "$stop" | "$CE" hook stop >/dev/null
}

guard_flow() {
	new_repo
	git checkout -q -b feature
	sed -i.bak 's/^no_suppression = true/no_suppression = false/' engine.toml
	rm -f engine.toml.bak
	git commit -qam loosen
	expect_fail "$CE" guard --base main
	expect_text "rules.no_suppression off" "$WORK/out"
}

report_flow() {
	new_repo
	expect_text '"matcher": "Skill"' .claude/settings.json
	expect_text '"matcher": "correction-to-rule|verify-feature"' .claude/settings.json
	for tool in verify-feature unrelated; do
		printf '{"cwd":"%s","hook_event_name":"PreToolUse","tool_name":"Skill","tool_input":{"skill":"%s","args":"private-argument"}}' "$PWD" "$tool" | "$CE" hook skill
	done
	printf '{"cwd":"%s","hook_event_name":"UserPromptExpansion","expansion_type":"slash_command","command_name":"correction-to-rule"}' "$PWD" | "$CE" hook skill
	if grep -Eq 'private-argument|unrelated' .engine/events.jsonl; then
		return 1
	fi
	printf 'import time\ntime.sleep(1)\n' >b.py
	stop="{\"cwd\":\"$WORK/repo\",\"session_id\":\"report-flow\",\"hook_event_name\":\"Stop\"}"
	for _attempt in 1 2 3; do
		if printf '%s' "$stop" | "$CE" hook stop >"$WORK/out" 2>&1; then
			return 1
		fi
		expect_text 'banned:time.sleep' "$WORK/out"
	done
	printf '%s' "$stop" | "$CE" hook stop >"$WORK/out" 2>&1
	expect_text '本次放行' "$WORK/out"
	git add b.py
	expect_fail "$CE" check --gate commit
	"$CE" stats --by-agent --json >"$WORK/stats"
	expect_text '"gate": "commit"' "$WORK/stats"
	"$CE" report >/dev/null
	test -s .engine/report.html
	expect_text '"schema":3' .engine/report.html
	expect_text '"health":{' .engine/report.html
	expect_text '"gates":{' .engine/report.html
	expect_text '"daily":\[\["[0-9-]*",0,3,1,0,0\]\]' .engine/report.html
	expect_text '"trial":\[' .engine/report.html
	expect_text '"activity":{' .engine/report.html
	expect_text '"codex":{' .engine/report.html
	expect_text '"source":"agent","name":"verify-feature","count":1' .engine/report.html
	expect_text '"source":"user","name":"correction-to-rule","count":1' .engine/report.html
	expect_text '"source":"command","name":"rule ban","count":1' .engine/report.html
	expect_text '"longest":{"banned:time.sleep":4}' .engine/report.html
	expect_text '"released":{"banned:time.sleep":1}' .engine/report.html
}

fix_flow() {
	new_repo
	printf 'import os\nx = 1\n' >c.py
	expect_fail "$CE" check
	expect_text "ruff:F401" "$WORK/out"
	"$CE" fix >/dev/null
	"$CE" check >/dev/null
}

mypy_flow() {
	PATH="$HERE/.venv/bin:$HERE/venv/bin:$PATH"
	export PATH
	new_repo
	printf '\n[mypy]\nenabled = true\ntargets = ["typed.py"]\n' >>engine.toml
	printf 'old: int = "existing"\n' >typed.py
	"$CE" baseline --rule mypy: >/dev/null
	"$CE" check --gate ci >/dev/null
	printf 'new: int = "introduced"\n' >>typed.py
	expect_fail "$CE" check --gate ci
	expect_text 'typed.py:2.*mypy:assignment' "$WORK/out"
	"$CE" report >/dev/null
	expect_text 'mypy:assignment' .engine/report.html
}

init_flow() {
	PATH="$HERE/.venv/bin:$HERE/venv/bin:$PATH"
	export PATH
	mkdir "$WORK/init"
	cd "$WORK/init"
	git init -q
	printf '[mypy]\n' >mypy.ini
	printf '[pytest]\n' >pytest.ini
	mkdir tests
	printf 'def test_ready() -> None:\n    assert 1 + 1 == 2\n' >tests/test_ready.py
	printf 'old: int = "existing"\n' >a.py
	"$CE" init --agents claude >"$WORK/out"
	expect_text '已绑定 Mypy' "$WORK/out"
	expect_text '创建 .github/workflows/vibe-engine.yml' "$WORK/out"
	workflow=.github/workflows/vibe-engine.yml
	version="$("$CE" --version)"
	version="${version##* }"
	grep -Fxq "          pip install -- vibe-engine==$version" "$workflow"
	cp "$workflow" "$WORK/workflow-before"
	expect_text '通过' "$WORK/out"
	expect_text '环境诊断' "$WORK/out"
	expect_text '首次检查' "$WORK/out"
	expect_text '^name = "pytest"' engine.toml
	expect_text 'mypy:assignment' .engine/baseline.json
	printf 'jobs:\n  check:\n    steps:\n      - run: vibe-engine check --gate ci\n' >.github/workflows/ci.yml
	"$CE" init --agents claude --install-spec '.[dev]' >"$WORK/out"
	expect_text '在 .github/workflows/ci\.yml 中也找到 .*vibe-engine check --gate ci.*' "$WORK/out"
	cmp "$workflow" "$WORK/workflow-before"
	printf 'jobs:\n  check:\n    steps:\n      - run: sh scripts/check.sh\n' >.github/workflows/ci.yml
	"$CE" init --agents claude --install-spec '.[dev]' --force >"$WORK/out"
	if grep -q '请检查是否重复运行' "$WORK/out"; then
		return 1
	fi
	grep -Fxq "          pip install -- '.[dev]'" "$workflow"
	expect_text '^\[mypy\]' engine.toml
	for rule in ANN001 ANN201 PT010 PT011 PT012 PT015 PT017; do
		expect_text "^extend_select = .*\"$rule\"" engine.toml
	done
	printf '{"cwd":"%s","hook_event_name":"SessionStart"}' "$PWD" | "$CE" hook session >"$WORK/out"
	expect_text '为函数参数和公开函数返回值标注具体类型' "$WORK/out"
	"$CE" doctor >"$WORK/out"
	expect_text '1 处存量违规' "$WORK/out"
	"$CE" check >/dev/null
	cp engine.toml "$WORK/engine-before"
	"$CE" init --agents claude --with-mypy >/dev/null
	cmp engine.toml "$WORK/engine-before"
	test ! -e .githooks/commit-msg
	printf '\n[init]\ncommit_msg = true\n' >>engine.toml
	"$CE" init --agents claude --no-commands >"$WORK/out"
	expect_text '已启用 .githooks/commit-msg' "$WORK/out"
	test -x .githooks/commit-msg
	git config user.name Test
	git config user.email test@example.invalid
	git config commit.gpgsign false
	git add a.py tests mypy.ini pytest.ini engine.toml .engine/baseline.json
	expect_fail git commit --allow-empty -m '修复启动' -m 'fix: 正文不能代替标题'
	expect_text 'fix(cli): 处理空配置导致的启动失败' "$WORK/out"
	expect_fail git rev-parse --verify HEAD
	git commit --allow-empty -m 'fix(cli): 修复启动' >"$WORK/out"
	test "$(git log -1 --format=%s)" = 'fix(cli): 修复启动'
	mkdir "$WORK/explicit"
	cd "$WORK/explicit"
	git init -q
	printf 'old: int = "existing"\n' >a.py
	"$CE" init --agents claude --with-mypy --dry-run >"$WORK/out"
	expect_text '将写入 engine.toml' "$WORK/out"
	test ! -e engine.toml
	"$CE" init --agents claude --with-mypy >"$WORK/out"
	expect_text '记录了 1 处存量' "$WORK/out"
	expect_text 'mypy:assignment' .engine/baseline.json
	"$CE" check >/dev/null
	cd "$HERE"
}

uninstall_flow() {
	mkdir "$WORK/uninstall"
	cd "$WORK/uninstall"
	git init -q
	mkdir .claude
	printf '{"permissions":{"allow":["Read"]}}\n' >.claude/settings.json
	cp .claude/settings.json "$WORK/settings-before"
	printf 'x = 1\n' >a.py
	"$CE" init --agents claude --baseline >"$WORK/out"
	printf '\n[init]\ncommit_msg = true\n' >>engine.toml
	cp engine.toml "$WORK/config-edited"
	"$CE" init --agents claude >"$WORK/out"
	test -x .githooks/commit-msg
	workflow=.github/workflows/vibe-engine.yml
	printf 'name: custom\n' >.github/workflows/ci.yml
	cp .claude/settings.json "$WORK/settings-installed"
	"$CE" uninstall --purge >"$WORK/out"
	expect_text '项目卸载预览' "$WORK/out"
	expect_text '删除 .github/workflows/vibe-engine.yml' "$WORK/out"
	expect_text '保留 engine.toml' "$WORK/out"
	cmp .claude/settings.json "$WORK/settings-installed"
	test -s "$workflow"
	test "$(git config --get core.hooksPath)" = .githooks
	"$CE" uninstall --yes >"$WORK/out"
	cmp .claude/settings.json "$WORK/settings-before"
	test ! -e "$workflow"
	test ! -e .githooks/pre-commit
	test ! -e .githooks/commit-msg
	test ! -e .claude/skills/verify-feature/SKILL.md
	expect_fail git config --get core.hooksPath
	test -s engine.toml
	test -s .engine/baseline.json
	test -s docs/feature-map.md
	"$CE" uninstall --yes --purge >"$WORK/out"
	cmp engine.toml "$WORK/config-edited"
	test ! -e .engine/baseline.json
	test ! -e docs/feature-map.md
	cmp .claude/settings.json "$WORK/settings-before"
	grep -Fxq 'name: custom' .github/workflows/ci.yml
	grep -Fxq 'x = 1' a.py
}

architecture_flow() {
	new_repo
	sed -i.bak 's/^import_cycles = "off"/import_cycles = "on"/' engine.toml
	rm -f engine.toml.bak
	mkdir ui core
	printf 'from core import b as b\n' >ui/a.py
	printf 'from ui import a as a\n' >core/b.py
	printf 'from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import d as d\n' >c.py
	printf 'import c as c\n' >d.py
	git add .
	expect_fail "$CE" check --gate commit
	expect_text 'core/b.py:1.*engine:import-cycle' "$WORK/out"
	expect_text 'ui/a.py:1.*engine:import-cycle' "$WORK/out"
	expect_text 'core/b.py → ui/a.py → core/b.py' "$WORK/out"
	if grep -Eq '^[cd]\.py:.*engine:import-cycle' "$WORK/out"; then
		return 1
	fi
	"$CE" baseline --rule engine:import-cycle >/dev/null
	git add .engine/baseline.json
	"$CE" check --gate commit >/dev/null
	cp .engine/baseline.json "$WORK/architecture-baseline"
	"$CE" check --gate hook >/dev/null
	cmp "$WORK/architecture-baseline" .engine/baseline.json
	"$CE" rule boundary ui --forbid core --why "layers" --instead "use the interface" --bad 'import core.b' >/dev/null
	"$CE" graph --depth 2 >"$WORK/graph"
	"$CE" graph --depth 2 >"$WORK/graph-second"
	cmp "$WORK/graph" "$WORK/graph-second"
	expect_text '^flowchart LR$' "$WORK/graph"
	expect_text '==>|循环, 违反边界|' "$WORK/graph"
	expect_text '-\.->|仅类型|' "$WORK/graph"
	"$CE" graph --focus ui.a --depth 2 >"$WORK/graph-focus"
	expect_text 'core/b.py' "$WORK/graph-focus"
	if grep -q '"c.py"' "$WORK/graph-focus"; then
		return 1
	fi
	mkdir js
	printf '{"compilerOptions":{"paths":{"@js/*":["./*"]}}}\n' >js/tsconfig.json
	printf 'import type { B } from "@js/b";\nexport type A = B;\n' >js/a.ts
	printf 'import { A } from "./a.js";\nexport type B = A;\n' >js/b.ts
	"$CE" graph --focus js --depth 2 >"$WORK/graph-js"
	expect_text '-\.->|仅类型|' "$WORK/graph-js"
	if grep -q '循环' "$WORK/graph-js"; then
		return 1
	fi
	printf 'import { B } from "@js/b";\nexport type A = B;\n' >js/a.ts
	"$CE" graph --focus js --depth 2 >"$WORK/graph-js"
	test "$(grep -c '==>|循环|' "$WORK/graph-js")" -eq 2
	git add js
	expect_fail "$CE" check --gate commit
	expect_text 'js/a.ts:1.*engine:import-cycle' "$WORK/out"
}

freeze_flow() {
	new_repo
	printf '\n[[frozen]]\npaths = ["a.py"]\nwhy = "stable interface"\ninstead = "add a new module"\n' >>engine.toml
	printf '\n[[frozen]]\npaths = ["expired.py"]\nwhy = "iteration scope"\ninstead = "use another module"\nuntil = "2000-01-01"\n' >>engine.toml
	git add engine.toml
	git commit -qm freeze
	git checkout -qb change
	"$CE" doctor >"$WORK/out"
	expect_text '冻结已到期，可以删除：expired.py' "$WORK/out"
	printf 'x = 3\n' >expired.py
	"$CE" guard --base main >/dev/null
	payload="{\"cwd\":\"$PWD\",\"session_id\":\"freeze-flow\",\"hook_event_name\":\"UserPromptSubmit\"}"
	printf '%s' "$payload" | "$CE" hook prompt
	git mv a.py moved.py
	stop="{\"cwd\":\"$PWD\",\"session_id\":\"freeze-flow\",\"hook_event_name\":\"Stop\"}"
	if printf '%s' "$stop" | "$CE" hook stop >"$WORK/out" 2>&1; then
		return 1
	fi
	expect_text 'frozen:a.py' "$WORK/out"
	expect_fail "$CE" guard --base main
	expect_text 'frozen:a.py.*a.py 相对 main 有改动' "$WORK/out"
	sed -i.bak 's/paths = \["a.py"\]/paths = ["different.py"]/' engine.toml
	rm -f engine.toml.bak
	expect_fail "$CE" guard --base main
	expect_text 'frozen:a.py narrowed scope or expiry' "$WORK/out"
	expect_text 'frozen:a.py.*a.py 相对 main 有改动' "$WORK/out"
	printf '\n[[loosened]]\nwhat = "frozen:a.py narrowed scope or expiry"\nwhy = "approved scope change"\ndate = "2026-01-01"\n' >>engine.toml
	expect_fail "$CE" guard --base main
	expect_text 'frozen:a.py.*a.py 相对 main 有改动' "$WORK/out"
	git mv moved.py a.py
	"$CE" guard --base main >/dev/null
	rm a.py
	expect_fail "$CE" guard --base main
	expect_text 'frozen:a.py.*a.py 相对 main 有改动' "$WORK/out"
	git restore a.py
	printf '\n[[frozen]]\npaths = ["proto/**/schema?.txt"]\nwhy = "stable schemas"\ninstead = "add another interface"\n' >>engine.toml
	mkdir -p proto/v1
	printf 'example\n' >proto/v1/schema10.txt
	"$CE" guard --base main >/dev/null
	printf 'example\n' >proto/v1/schema1.txt
	expect_fail "$CE" guard --base main
	expect_text 'proto/v1/schema1.txt 相对 main 有改动' "$WORK/out"
}

docs_flow() {
	new_repo
	printf '\n[docs]\nenabled = true\n' >>engine.toml
	mkdir -p docs/sub
	printf '# Target\n' >docs/target.md
	printf '[target](/target.md?view=1#target)\n' >docs/sub/guide.md
	printf '[target](docs/target.md)\n' >README.md
	expect_fail "$CE" check
	expect_text 'docs/sub/guide.md:1.*docs:absolute-link' "$WORK/out"
	"$CE" fix --rule docs:absolute-link --dry-run >"$WORK/out"
	expect_text '\.\./target\.md?view=1#target' "$WORK/out"
	test "$(cat docs/sub/guide.md)" = '[target](/target.md?view=1#target)'
	"$CE" fix --rule docs:absolute-link >/dev/null
	test "$(cat docs/sub/guide.md)" = '[target](../target.md?view=1#target)'
	git add -A
	git commit -qm docs
	payload="{\"cwd\":\"$PWD\",\"session_id\":\"docs-flow\",\"hook_event_name\":\"UserPromptSubmit\"}"
	printf '%s' "$payload" | "$CE" hook prompt
	git rm -q docs/target.md
	stop="{\"cwd\":\"$PWD\",\"session_id\":\"docs-flow\",\"hook_event_name\":\"Stop\"}"
	if printf '%s' "$stop" | "$CE" hook stop >"$WORK/out" 2>&1; then
		return 1
	fi
	expect_text 'docs:link' "$WORK/out"
	expect_text 'README.md:1' "$WORK/out"
	git diff --quiet HEAD -- README.md
	printf '# Target\n' >docs/target.md
	expect_fail "$CE" check --gate commit
	expect_text 'README.md:1.*docs:link' "$WORK/out"
	git add docs/target.md
	"$CE" check --gate ci >/dev/null
}

cd "$HERE"
case "${1:-}" in
check) check_flow ;;
hook) hook_stop ;;
guard) guard_flow ;;
report) report_flow ;;
fix) fix_flow ;;
mypy) mypy_flow ;;
init) init_flow; sh scripts/run-tests.sh tests/test_init_wizard.py ;;
init-shell) init_flow ;;
uninstall) uninstall_flow ;;
architecture) architecture_flow ;;
freeze) freeze_flow ;;
docs) docs_flow ;;
*)
	echo "用法：verify-engine.sh check|hook|guard|report|fix|mypy|init|init-shell|uninstall|architecture|freeze|docs" >&2
	exit 2
	;;
esac
echo "通过：$1"
