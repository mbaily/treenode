#!/usr/bin/env bash
# Deploy treenode from this git repo to /opt/treenode_tui and restart treenode-web.
# Usage: ./deploy.sh   (or: TARGET_DIR=/opt/custom ./deploy.sh)
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${TARGET_DIR:-/opt/treenode_tui}"
SERVICE_NAME="${SERVICE_NAME:-treenode-web}"

if [[ $EUID -eq 0 ]]; then
    USER_NAME="${SUDO_USER:-mbaily}"
    RUN_ROOT=()
else
    USER_NAME="$(id -un)"
    RUN_ROOT=(sudo)
fi
GROUP_NAME="$(id -gn "$USER_NAME")"
USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"

uv_bin="$(command -v uv || true)"
for cand in "$USER_HOME/.local/bin/uv" "$USER_HOME/.cargo/bin/uv" /usr/local/bin/uv; do
    [[ -z "$uv_bin" && -x "$cand" ]] && uv_bin="$cand"
done
[[ -n "$uv_bin" ]] || { echo "deploy.sh: cannot find uv for $USER_NAME" >&2; exit 1; }

run_as_user() {
    if [[ $EUID -eq 0 ]]; then
        sudo -u "$USER_NAME" -H "$@"
    else
        "$@"
    fi
}

echo "== Deploying treenode: $SOURCE_DIR -> $TARGET_DIR"
"${RUN_ROOT[@]}" install -d -o "$USER_NAME" -g "$GROUP_NAME" -m 0755 "$TARGET_DIR"

echo "== Syncing application files"
run_as_user rsync -a --delete \
    --exclude=".git/" \
    --exclude=".venv/" \
    --exclude=".pytest_cache/" \
    --exclude="__pycache__/" \
    --exclude="*.pyc" \
    --exclude="tests/" \
    --exclude="*.db" \
    --exclude="*.db-wal" \
    --exclude="*.db-shm" \
    --exclude="*.bak-*" \
    --exclude="*.swp" \
    --exclude=".*.swp" \
    --exclude="help.txt" \
    --exclude="node_types_and_todo_lists.txt" \
    --exclude="sample_markdown.md" \
    --exclude="treenode_tui/" \
    --exclude="frontend/" \
    --exclude="node_modules/" \
    --exclude="tools/" \
    --exclude="src/treenode/web/static/tailwind.js" \
    --exclude="AGENTS.md" \
    "$SOURCE_DIR/" "$TARGET_DIR/"

echo "== Syncing production Python environment ($TARGET_DIR/.venv)"
run_as_user bash -c "cd '$TARGET_DIR' && '$uv_bin' sync --no-dev --frozen --quiet"

echo "== Updating CLI symlinks in $USER_HOME/.local/bin"
run_as_user mkdir -p "$USER_HOME/.local/bin"
run_as_user ln -sf "$TARGET_DIR/.venv/bin/treenode-ctl" "$USER_HOME/.local/bin/treenode-ctl"
run_as_user ln -sf "$TARGET_DIR/.venv/bin/treenode" "$USER_HOME/.local/bin/treenode"

echo "== Installing systemd unit ($SERVICE_NAME)"
tmp_unit="$(mktemp)"
trap 'rm -f "$tmp_unit"' EXIT
sed \
    -e "s|/opt/treenode_tui|$TARGET_DIR|g" \
    -e "s|^User=.*|User=$USER_NAME|" \
    -e "s|^Group=.*|Group=$GROUP_NAME|" \
    -e "s|^Environment=HOME=.*|Environment=HOME=$USER_HOME|" \
    "$TARGET_DIR/deploy/treenode-web.service" > "$tmp_unit"
"${RUN_ROOT[@]}" install -m 0644 "$tmp_unit" "/etc/systemd/system/${SERVICE_NAME}.service"
"${RUN_ROOT[@]}" systemctl daemon-reload
"${RUN_ROOT[@]}" systemctl enable "$SERVICE_NAME" >/dev/null
"${RUN_ROOT[@]}" systemctl restart "$SERVICE_NAME"
sleep 1

state="$("${RUN_ROOT[@]}" systemctl is-active "$SERVICE_NAME" || true)"
echo "$SERVICE_NAME: $state"
if [[ "$state" != "active" ]]; then
    "${RUN_ROOT[@]}" systemctl --no-pager --lines=20 status "$SERVICE_NAME" || true
    exit 1
fi
run_as_user "$TARGET_DIR/.venv/bin/treenode-ctl" list || true
