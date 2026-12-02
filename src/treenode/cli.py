"""Command-line entry point:

  treenode PATH.db [--readonly]
  treenode export DB.db [OUT|-] [--fmt FMT] [--subtree TARGET ...]
  treenode import DB.db [IN|-]  [--fmt FMT] [--target TARGET]
                  [--child|--below|--above|--top] [--merge] [--merge-key FIELD]
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from treenode import __version__
from treenode.config import load_config
from treenode.core.store import Store
from treenode.db.connection import backup
from treenode.errors import TreenodeError, ValidationError
from treenode.io import FORMATS, export_text, guess_format, import_text, resolve_target


def _fmt_choices() -> list[str]:
    return sorted(FORMATS)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "export" and not Path("export").is_file():
        return _parse_export(raw[1:])
    if raw and raw[0] == "import" and not Path("import").is_file():
        return _parse_import(raw[1:])
    p = argparse.ArgumentParser(
        prog="treenode",
        description="Hierarchical tree node editor (also: `treenode export ...`, `treenode import ...`)",
    )
    p.add_argument("path", type=Path, help="SQLite database file (created if missing)")
    p.add_argument("--readonly", action="store_true", help="open read-only")
    p.add_argument("--version", action="version", version=f"treenode {__version__}")
    ns = p.parse_args(raw)
    ns.subcommand = None
    return ns


def _parse_export(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="treenode export",
        description="Export a database or selected subtree(s) to JSON, JSONL, OPML, Markdown, CSV, or TXT.",
    )
    p.add_argument("db", type=Path, help="SQLite database file")
    p.add_argument("output", nargs="?", default="-", help="output file path, or '-' for stdout (default: '-')")
    p.add_argument("--fmt", "-f", choices=_fmt_choices(), default=None,
                   help="output format (default: inferred from filename, or 'json' for stdout)")
    p.add_argument("--subtree", "-s", action="append", default=[], metavar="TARGET",
                   help="export only this node's subtree (#ID or slash path; repeatable)")
    ns = p.parse_args(argv)
    ns.subcommand = "export"
    return ns


def _parse_import(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="treenode import",
        description="Import nodes from JSON, JSONL, OPML, Markdown, CSV, or TXT into a database.",
    )
    p.add_argument("db", type=Path, help="SQLite database file (created if missing)")
    p.add_argument("input", nargs="?", default="-", help="input file path, or '-' for stdin (default: '-')")
    p.add_argument("--fmt", "-f", choices=_fmt_choices(), default=None,
                   help="input format (default: inferred from filename, or 'json' for stdin)")
    p.add_argument("--target", "-t", default=None, metavar="TARGET",
                   help="target node (#ID or slash path); defaults to top level")
    place = p.add_mutually_exclusive_group()
    place.add_argument("--child", action="store_const", const="child", dest="where",
                       help="insert as children of --target (default when --target is given)")
    place.add_argument("--below", action="store_const", const="below", dest="where",
                       help="insert as siblings immediately below --target")
    place.add_argument("--above", action="store_const", const="above", dest="where",
                       help="insert as siblings immediately above --target")
    place.add_argument("--top", action="store_const", const="top", dest="where",
                       help="insert at top level")
    p.add_argument("--merge", action="store_true",
                   help="non-destructive upsert: match existing siblings by name (or --merge-key)")
    p.add_argument("--merge-key", default=None, metavar="FIELD",
                   help="field name used to match existing nodes during merge (implies --merge)")
    ns = p.parse_args(argv)
    ns.subcommand = "import"
    return ns


def _run_export(args: argparse.Namespace) -> int:
    if not args.db.exists():
        print(f"treenode export: {args.db}: no such file", file=sys.stderr)
        return 1
    out = args.output
    try:
        fmt = args.fmt or ("json" if out == "-" else guess_format(out))
        store = Store.open(args.db, readonly=True)
        try:
            roots = [resolve_target(store, ref) for ref in args.subtree] if args.subtree else None
            payload = export_text(store, fmt, roots)
        finally:
            store.close()
        if out == "-":
            sys.stdout.write(payload)
        else:
            Path(out).expanduser().write_text(payload, encoding="utf-8")
    except (sqlite3.DatabaseError, TreenodeError, OSError) as e:
        print(f"treenode export: {e}", file=sys.stderr)
        return 1
    return 0


def _run_import(args: argparse.Namespace) -> int:
    config = load_config()
    inp = args.input
    where = args.where
    if where in ("below", "above") and not args.target:
        print(f"treenode import: --{where} requires --target", file=sys.stderr)
        return 1
    if where is None:
        where = "child" if args.target else "top"
    if where == "top" and args.target:
        print("treenode import: cannot combine --top with --target", file=sys.stderr)
        return 1

    try:
        fmt = args.fmt or ("json" if inp == "-" else guess_format(inp))
        if inp == "-":
            data = sys.stdin.read()
        else:
            data = Path(inp).expanduser().read_text(encoding="utf-8-sig")

        existed = args.db.exists()
        store = Store.open(args.db, readonly=False, undo_depth=config["undo_depth"])
        try:
            if existed and config["backup"]["enabled"]:
                backup(args.db, config["backup"]["keep"], store.conn)
            target_id = resolve_target(store, args.target) if args.target else None
            stats: dict[str, int] = {}
            new_ids = import_text(
                store,
                fmt,
                data,
                where=where,
                target_id=target_id,
                merge=args.merge or bool(args.merge_key),
                merge_key=args.merge_key,
                stats=stats,
            )
            if where == "child" and target_id is not None:
                from treenode.core import ops
                ops.set_expanded(store, target_id, True)
        finally:
            store.close()
    except (sqlite3.DatabaseError, TreenodeError, OSError) as e:
        print(f"treenode import: {e}", file=sys.stderr)
        return 1

    if args.merge or args.merge_key:
        print(f"merged: {stats.get('created', 0)} created, {stats.get('updated', 0)} updated")
    else:
        n = len(new_ids)
        print(f"imported {n} top-level node" + ("" if n == 1 else "s"))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.subcommand == "export":
        return _run_export(args)
    if args.subcommand == "import":
        return _run_import(args)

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
