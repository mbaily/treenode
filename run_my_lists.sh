#!/usr/bin/env bash
# Run treenode. Usage: ./run_my_lists.sh [FILE.db] [--readonly]
# With no file, opens /encrypted/web_apps_data/treenode_tui/my_lists.db.
# Relative paths are relative to where you run this, not to the repo.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! command -v uv >/dev/null 2>&1; then
    echo "run_my_lists.sh: 'uv' is required (https://docs.astral.sh/uv/)" >&2
    exit 1
fi
if [[ $# -eq 0 || "$1" == -* ]]; then
    set -- /encrypted/web_apps_data/treenode_tui/my_lists.db "$@"
fi
exec uv run --quiet --project "$here" treenode "$@"
