#!/usr/bin/env bash
# Install the treenode web service (deployed to /opt/treenode_tui) and its Caddy
# route on this machine. Run from the repo as mbaily:  sudo deploy/install.sh
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(dirname "$here")"
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
user="${SUDO_USER:-mbaily}"

"$repo/deploy.sh"

echo "== Caddy login users (/etc/caddy/treenode-users)"
if [[ ! -s /etc/caddy/treenode-users && ! -t 0 ]]; then
    echo "No web login yet and no terminal to ask for one. Create it, then re-run this script:"
    echo "  sudo bash -c 'umask 027; printf \"%s %s\\n\" $user \"\$(caddy hash-password)\" > /etc/caddy/treenode-users; chown root:caddy /etc/caddy/treenode-users'"
    echo "(the service is running on 127.0.0.1:3109; the Caddy route is not added yet)"
    exit 2
fi
if [[ ! -s /etc/caddy/treenode-users ]]; then
    read -rp "web login user name [$user]: " login; login="${login:-$user}"
    hash="$(caddy hash-password)"          # prompts for the password twice
    printf '%s %s\n' "$login" "$hash" > /etc/caddy/treenode-users
    chown root:caddy /etc/caddy/treenode-users
    chmod 0640 /etc/caddy/treenode-users
fi

echo "== Caddy route"
backup=""
if ! grep -q "handle_path /treenode_web/" /etc/caddy/Caddyfile; then
    backup="/etc/caddy/Caddyfile.before-treenode-web.$(date +%Y%m%dT%H%M%S)"
    cp -p /etc/caddy/Caddyfile "$backup"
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
if ! sudo -u caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile; then
    if [[ -n "$backup" ]]; then
        cp -p "$backup" /etc/caddy/Caddyfile
        echo "Caddy config did not validate; restored $backup (Caddy not reloaded)" >&2
    fi
    exit 1
fi
systemctl reload caddy

echo "== done"
systemctl --no-pager --lines=3 status treenode-web || true
echo
echo "Map databases to subpaths (as $user):  treenode-ctl add ~/notes/work.db work"
echo "                                        treenode-ctl list | treenode-ctl remove work"
echo "Then browse to https://nucbox3.local:9443/treenode_web/  (lists them all)"
