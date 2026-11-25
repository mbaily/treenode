"""`treenode-web [PATH.db] [--host H] [--port P] [--root-path /prefix] [--readonly]`

Without PATH, reopens the database it served last (see treenode-ctl), or
starts with none open. Switch databases at any time with `treenode-ctl open`.
"""

import argparse
import ipaddress
import json
import socket
import sys
from pathlib import Path

from treenode import __version__
from treenode.config import load_config
from treenode.errors import TreenodeError
from treenode.web import paths


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(socket.gethostbyname(host)).is_loopback
    except (OSError, ValueError):
        return False


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="treenode-web", description="Web UI for treenode databases")
    p.add_argument("path", type=Path, nargs="?",
                   help="database to open (default: the one opened last, if any)")
    p.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=paths.DEFAULT_PORT)
    p.add_argument("--root-path", default="",
                   help="public path prefix when not given by X-Forwarded-Prefix, e.g. /treenode_web")
    p.add_argument("--readonly", action="store_true", help="open PATH read-only")
    p.add_argument("--create", action="store_true", help="create PATH if it does not exist")
    p.add_argument("--token-file", type=Path, default=None,
                   help=f"admin token for treenode-ctl (default {paths.token_file()})")
    p.add_argument("--state-file", type=Path, default=None,
                   help=f"remembers the open database (default {paths.state_file()})")
    p.add_argument("--version", action="version", version=f"treenode-web {__version__}")
    args = p.parse_args(argv)
    config = load_config()
    token_file = args.token_file or paths.token_file()
    state_file = args.state_file or paths.state_file()
    token = paths.ensure_token(token_file)

    from treenode.web.app import create_app

    app = create_app(None, default_currency=config["default_currency"], token=token,
                     state_file=state_file, undo_depth=config["undo_depth"])
    state = app.state.tn
    target, readonly, create = args.path, args.readonly, args.create or args.path is not None
    if target is None and state_file.exists():
        try:
            remembered = json.loads(state_file.read_text())
            target, readonly, create = Path(remembered["db"]), bool(remembered.get("readonly")), False
        except (ValueError, KeyError, OSError):
            target = None
    if target is not None:
        try:
            state.open_db(target.expanduser().resolve(), create=create, readonly=readonly)
            print(f"treenode-web: opened {state.store.path}", file=sys.stderr)
        except TreenodeError as e:
            if args.path is not None:
                print(f"treenode-web: {e}", file=sys.stderr)
                return 1
            print(f"treenode-web: could not reopen {target}: {e}; starting with no database",
                  file=sys.stderr)
    else:
        print("treenode-web: no database open — use: treenode-ctl open PATH", file=sys.stderr)
    if not _is_loopback(args.host):
        print(f"treenode-web: WARNING: listening on {args.host} — the web UI has no login of its "
              "own; put it behind an authenticating proxy.", file=sys.stderr)

    import uvicorn

    print(f"treenode-web: listening on http://{args.host}:{args.port}/", file=sys.stderr)
    try:
        uvicorn.run(app, host=args.host, port=args.port, root_path=args.root_path,
                    log_level="warning", proxy_headers=False)
    finally:
        if state.store is not None:
            state.store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
