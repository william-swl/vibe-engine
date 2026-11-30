#!/bin/sh
set -eu

repo_root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)
PATH="$repo_root/.venv/bin:$repo_root/venv/bin:$PATH"
PYTHONPATH="$repo_root/src${PYTHONPATH:+:$PYTHONPATH}"
export PATH PYTHONPATH
exec vibe-engine "$@"
