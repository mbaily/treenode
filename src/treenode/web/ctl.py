"""`treenode-ctl` — manage which databases a running treenode-web serves.

    treenode-ctl add PATH [NAME] [--create] [--readonly]   serve PATH at …/NAME/
    treenode-ctl list                                       show all mappings
    treenode-ctl remove NAME                                stop serving NAME

Talks to the server's admin API on its local port (not through the reverse
proxy), authenticated with the token in ~/.config/treenode/web-token.
"""

import argparse
import json
import sys
import urllib.error
import urllib.parse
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


def _row(m: dict) -> str:
    if m.get("error"):
        state = f"ERROR: {m['error']}"
    else:
        state = f"{m['nodes']} node(s)" + (", read-only" if m["readonly"] else "")
    return f"{m['url']:<28} {m['path']}  [{state}]"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="treenode-ctl",
                                description="Manage the databases served by treenode-web")
    p.add_argument("--url", default=paths.default_url(),
                   help="server's local address (default $TREENODE_WEB_URL or "
                        f"http://127.0.0.1:{paths.DEFAULT_PORT})")
    p.add_argument("--token-file", type=Path, default=None,
                   help=f"admin token (default {paths.token_file()})")
    p.add_argument("--version", action="version", version=f"treenode-ctl {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="serve a database file at a new subpath")
    a.add_argument("path", type=Path)
    a.add_argument("name", nargs="?", help="subpath name (default: the file name)")
    a.add_argument("--create", action="store_true", help="create the file if it does not exist")
    a.add_argument("--readonly", action="store_true", help="serve it read-only")
    sub.add_parser("list", aliases=["ls"], help="list subpaths and their database files")
    r = sub.add_parser("remove", aliases=["rm"], help="stop serving a subpath (the file is kept)")
    r.add_argument("name")
    args = p.parse_args(argv)

    tf = args.token_file or paths.token_file()
    try:
        token = tf.read_text().strip()
    except OSError:
        raise SystemExit(f"treenode-ctl: cannot read token file {tf} — has treenode-web been "
                         "started as this user?") from None
    if args.cmd == "add":
        path = args.path.expanduser().resolve()   # the server's cwd differs from ours
        m = _call(args.url, token, "POST", "/admin/mounts",
                  {"path": str(path), "name": args.name, "create": args.create,
                   "readonly": args.readonly})
        print(f"added  {_row(m)}")
    elif args.cmd in ("list", "ls"):
        mounts = _call(args.url, token, "GET", "/admin/mounts")["mounts"]
        if not mounts:
            print("no databases mounted")
        for m in mounts:
            print(_row(m))
    else:
        res = _call(args.url, token, "DELETE", "/admin/mounts/" + urllib.parse.quote(args.name, safe=""))
        print(f"removed {res['removed']} ({res['path']} is untouched)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
