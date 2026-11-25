#!/usr/bin/env bash
# Serve a treenode database in the browser. Usage: ./run_web.sh [FILE.db] [--port N] [--host H] [--readonly]
# With no file, serves ./treenode.db in the current directory. Can run while the TUI has the same file open.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! command -v uv >/dev/null 2>&1; then
    echo "run_web.sh: 'uv' is required (https://docs.astral.sh/uv/)" >&2
    exit 1
fi
if [[ $# -eq 0 || "$1" == -* ]]; then
    set -- treenode.db "$@"
fi
exec uv run --quiet --project "$here" treenode-web "$@"
