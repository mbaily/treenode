"""`treenode-web PATH.db [--host H] [--port P] [--readonly]`"""

import argparse
import ipaddress
import socket
import sqlite3
import sys
from pathlib import Path

from treenode import __version__
from treenode.config import load_config
from treenode.core.store import Store
from treenode.errors import TreenodeError


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(socket.gethostbyname(host)).is_loopback
    except (OSError, ValueError):
        return False


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="treenode-web", description="Web UI for a treenode database")
    p.add_argument("path", type=Path, help="SQLite database file (created if missing)")
    p.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--readonly", action="store_true", help="serve read-only")
    p.add_argument("--version", action="version", version=f"treenode-web {__version__}")
    args = p.parse_args(argv)
    config = load_config()
    if args.readonly and not args.path.exists():
        print(f"treenode-web: {args.path}: no such file", file=sys.stderr)
        return 1
    try:
        store = Store.open(args.path, readonly=args.readonly, undo_depth=config["undo_depth"],
                           session="web")
    except sqlite3.DatabaseError as e:
        print(f"treenode-web: {args.path}: {e}", file=sys.stderr)
        return 1
    except (TreenodeError, OSError) as e:
        print(f"treenode-web: {e}", file=sys.stderr)
        return 1
    if not _is_loopback(args.host):
        print(f"treenode-web: WARNING: listening on {args.host} — there is no login; anyone who "
              "can reach this address can edit the database.", file=sys.stderr)

    import uvicorn

    from treenode.web.app import create_app

    app = create_app(store, default_currency=config["default_currency"])
    print(f"treenode-web: serving {args.path} on http://{args.host}:{args.port}/", file=sys.stderr)
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
