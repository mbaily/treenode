"""`treenode-ctl` — tell a running treenode-web which database to serve.

    treenode-ctl open PATH [--create] [--readonly]
    treenode-ctl status

Talks to the server's admin endpoint on its local port (not through the
reverse proxy), authenticated with the token in ~/.config/treenode/web-token.
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

from treenode import __version__
from treenode.web import paths


def _call(url: str, token: str, method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url.rstrip("/") + path, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", e.reason)
        except ValueError:
            msg = e.reason
        raise SystemExit(f"treenode-ctl: {msg}") from None
    except urllib.error.URLError as e:
        raise SystemExit(f"treenode-ctl: cannot reach {url} ({e.reason}) — is the service "
                         "running? (systemctl status treenode-web)") from None


def _describe(st: dict) -> str:
    if not st.get("open"):
        return "no database open"
    ro = " (read-only)" if st.get("readonly") else ""
    return f"serving {st['path']}{ro} — {st['nodes']} node(s)"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="treenode-ctl", description="Control a running treenode-web")
    p.add_argument("--url", default=paths.default_url(),
                   help="server's local address (default $TREENODE_WEB_URL or "
                        f"http://127.0.0.1:{paths.DEFAULT_PORT})")
    p.add_argument("--token-file", type=Path, default=None,
                   help=f"admin token (default {paths.token_file()})")
    p.add_argument("--version", action="version", version=f"treenode-ctl {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("open", help="switch the server to another database file")
    o.add_argument("path", type=Path)
    o.add_argument("--create", action="store_true", help="create the file if it does not exist")
    o.add_argument("--readonly", action="store_true", help="serve it read-only")
    sub.add_parser("status", help="show which database is being served")
    args = p.parse_args(argv)

    tf = args.token_file or paths.token_file()
    try:
        token = tf.read_text().strip()
    except OSError:
        raise SystemExit(f"treenode-ctl: cannot read token file {tf} — has treenode-web been "
                         "started as this user?") from None
    if args.cmd == "status":
        print(_describe(_call(args.url, token, "GET", "/admin/status")))
    else:
        path = args.path.expanduser().resolve()   # the server's cwd differs from ours
        st = _call(args.url, token, "POST", "/admin/open",
                   {"path": str(path), "create": args.create, "readonly": args.readonly})
        print(_describe(st))
    return 0


if __name__ == "__main__":
    sys.exit(main())
