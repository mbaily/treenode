#!/usr/bin/env bash
# Install the treenode web service and its Caddy route on this machine.
# Run from the repo as mbaily:  sudo deploy/install.sh   (re-runnable)
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(dirname "$here")"
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
user="${SUDO_USER:-mbaily}"

echo "== Python environment"
sudo -u "$user" bash -c "cd '$repo' && uv sync --quiet"

echo "== treenode-ctl on $user's PATH (~/.local/bin)"
sudo -u "$user" bash -c "mkdir -p ~/.local/bin && ln -sf '$repo/.venv/bin/treenode-ctl' ~/.local/bin/treenode-ctl"

echo "== systemd unit"
install -m 0644 "$here/treenode-web.service" /etc/systemd/system/treenode-web.service
systemctl daemon-reload
systemctl enable --now treenode-web
systemctl restart treenode-web

echo "== Caddy login users (/etc/caddy/treenode-users)"
if [[ ! -s /etc/caddy/treenode-users ]]; then
    read -rp "web login user name [$user]: " login; login="${login:-$user}"
    hash="$(caddy hash-password)"          # prompts for the password twice
    printf '%s %s\n' "$login" "$hash" > /etc/caddy/treenode-users
    chown root:caddy /etc/caddy/treenode-users
    chmod 0640 /etc/caddy/treenode-users
fi

echo "== Caddy route"
if ! grep -q "handle_path /treenode_web/" /etc/caddy/Caddyfile; then
    cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.before-treenode-web.$(date +%Y%m%dT%H%M%S)"
    python3 - "$here/treenode_web.caddy" <<'PY'
import sys, pathlib
snippet = pathlib.Path(sys.argv[1]).read_text()
cf = pathlib.Path("/etc/caddy/Caddyfile")
s = cf.read_text()
marker = "\t# Only explicitly configured app paths are published."
if marker not in s:
    sys.exit("could not find the catch-all marker in the Caddyfile; add deploy/treenode_web.caddy by hand")
cf.write_text(s.replace(marker, snippet.rstrip("\n") + "\n\n" + marker, 1))
PY
fi
sudo -u caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl reload caddy

echo "== done"
systemctl --no-pager --lines=3 status treenode-web || true
echo
echo "Map databases to subpaths (as $user):  treenode-ctl add ~/notes/work.db work"
echo "                                        treenode-ctl list | treenode-ctl remove work"
echo "Then browse to https://nucbox3.local:9443/treenode_web/  (lists them all)"
