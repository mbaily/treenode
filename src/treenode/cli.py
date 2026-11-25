"""Command-line entry point: `treenode PATH.db [--readonly]`."""

import argparse
import sqlite3
import sys
from pathlib import Path

from treenode import __version__
from treenode.config import load_config
from treenode.core.store import Store
from treenode.db.connection import backup
from treenode.errors import TreenodeError


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="treenode", description="Hierarchical tree node editor")
    p.add_argument("path", type=Path, help="SQLite database file (created if missing)")
    p.add_argument("--readonly", action="store_true", help="open read-only")
    p.add_argument("--version", action="version", version=f"treenode {__version__}")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = load_config()
    if args.readonly and not args.path.exists():
        print(f"treenode: {args.path}: no such file", file=sys.stderr)
        return 1
    try:
        existed = args.path.exists()
        # open first: this takes the single-writer lock (or fails cleanly)
        store = Store.open(args.path, readonly=args.readonly, undo_depth=config["undo_depth"])
        if existed and not args.readonly and config["backup"]["enabled"]:
            backup(args.path, config["backup"]["keep"], store.conn)
    except sqlite3.DatabaseError as e:
        print(f"treenode: {args.path}: {e}", file=sys.stderr)
        return 1
    except (TreenodeError, OSError) as e:
        print(f"treenode: {e}", file=sys.stderr)
        return 1

    from treenode.ui.app import TreenodeApp  # imported late: Textual is slow to import

    try:
        TreenodeApp(store, config).run()
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
