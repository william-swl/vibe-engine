#!/bin/sh
set -eu

if [ -x .venv/bin/python ]; then
	exec .venv/bin/python -m pytest -q "$@"
fi
if command -v python >/dev/null 2>&1; then
	exec python -m pytest -q "$@"
fi
exec python3 -m pytest -q "$@"
