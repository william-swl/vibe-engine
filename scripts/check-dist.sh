#!/bin/sh
set -eu

PYTHON="${PYTHON:-python3}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
ROOT="$(pwd)"

started=$(date +%s)
printf '%s\n' '构建源码包和安装包'
"$PYTHON" -m venv "$WORK/venv"
"$WORK/venv/bin/pip" install -q build
"$WORK/venv/bin/python" -m build --sdist --wheel --outdir "$WORK/dist" "$ROOT" >"$WORK/build.log" 2>&1 || {
	cat "$WORK/build.log"
	exit 1
}

printf '构建耗时：%s 秒\n' "$(($(date +%s) - started))"
SDIST_ALLOWED=".gitignore LICENSE PKG-INFO README.md pyproject.toml src tests"

fail=0

tar tzf "$WORK"/dist/*.tar.gz | sed 's|^[^/]*/||' | awk -F/ 'NF && $1 != "" {print $1}' | sort -u >"$WORK/sdist.top"
while read -r entry; do
	case " $SDIST_ALLOWED " in
	*" $entry "*) ;;
	*)
		echo "源码包里多了不该有的顶层条目：$entry" >&2
		fail=1
		;;
	esac
done <"$WORK/sdist.top"

unzip -Z1 "$WORK"/dist/*.whl | awk -F/ '{print $1}' | sort -u >"$WORK/wheel.top"
while read -r entry; do
	case "$entry" in
	vibe_engine | vibe_engine-*.dist-info) ;;
	*)
		echo "安装包里多了不该有的顶层条目：$entry" >&2
		fail=1
		;;
	esac
done <"$WORK/wheel.top"

for needed in vibe_engine/cli.py vibe_engine/templates/engine.toml vibe_engine/templates/skills/verify-feature/SKILL.md vibe_engine/presets/test-integrity.toml; do
	unzip -Z1 "$WORK"/dist/*.whl | grep -qx "$needed" || {
		echo "安装包里缺少：$needed" >&2
		fail=1
	}
done

if tar tzf "$WORK"/dist/*.tar.gz | grep -E '(^|/)\.engine/|(^|/)docs/|(^|/)\.claude/|(^|/)\.codex/|(^|/)\.agents/|events\.jsonl' >&2; then
	echo "源码包里有运行痕迹或本仓自己的接入文件" >&2
	fail=1
fi

mkdir "$WORK/unpacked"
tar xzf "$WORK"/dist/*.tar.gz -C "$WORK/unpacked"
SOURCE="$(find "$WORK/unpacked" -mindepth 1 -maxdepth 1 -type d)"
started=$(date +%s)
printf '%s\n' '在独立环境安装源码包和测试依赖'
"$WORK/venv/bin/pip" install -q "${SOURCE}[dev]" >"$WORK/install.log" 2>&1 || {
	cat "$WORK/install.log"
	exit 1
}
printf '依赖安装耗时：%s 秒\n' "$(($(date +%s) - started))"
started=$(date +%s)
printf '%s\n' '收集并运行源码包完整测试'
(cd "$SOURCE" && "$WORK/venv/bin/python" "$ROOT/scripts/run-dist-tests.py") || {
	echo "随源码包发布的测试没有通过" >&2
	fail=1
}

printf '源码包测试耗时：%s 秒\n' "$(($(date +%s) - started))"
[ "$fail" -eq 0 ] && echo "包内容检查通过：源码包 $(wc -l <"$WORK/sdist.top" | tr -d ' ') 个顶层条目，安装包只有 vibe_engine"
if [ "$fail" -eq 0 ] && [ -n "${DIST_OUTPUT_DIR:-}" ]; then
	mkdir "$DIST_OUTPUT_DIR"
	cp "$WORK"/dist/*.tar.gz "$WORK"/dist/*.whl "$DIST_OUTPUT_DIR/"
fi
exit "$fail"
