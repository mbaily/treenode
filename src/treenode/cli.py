"""Command-line entry point:

  treenode PATH.db [--readonly] [--no-auto-sync]
  treenode clone URL [LOCAL.db] [--user USER] [--password PASS] [--no-save-auth]
  treenode sync LOCAL.db [--full] [--user USER] [--password PASS]
  treenode remote LOCAL.db [status | set-url URL | auth | unlink]
  treenode export DB.db [OUT|-] [--fmt FMT] [--subtree TARGET ...]
  treenode import DB.db [IN|-]  [--fmt FMT] [--target TARGET]
                  [--child|--below|--above|--top] [--merge] [--merge-key FIELD]
"""

from __future__ import annotations

import argparse
import getpass
import os
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

from treenode import __version__
from treenode.config import Config, load_config
from treenode.core.remote_sync import (
    SyncAuthError,
    SyncError,
    clone_remote,
    default_local_filename,
    list_remote_mounts,
    load_auth,
    load_ca_cert,
    normalize_remote_url,
    remotes_path,
    save_auth,
    sync_once,
)
from treenode.core.store import Store
from treenode.db.connection import backup
from treenode.errors import TreenodeError, ValidationError
from treenode.io import (
    FORMATS,
    export_text,
    guess_format,
    import_text,
    resolve_target,
    write_text_atomic,
)


def _fmt_choices() -> list[str]:
    return sorted(FORMATS)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "export" and not Path("export").is_file():
        return _parse_export(raw[1:])
    if raw and raw[0] == "import" and not Path("import").is_file():
        return _parse_import(raw[1:])
    if raw and raw[0] == "clone" and not Path("clone").is_file():
        return _parse_clone(raw[1:])
    if raw and raw[0] == "sync" and not Path("sync").is_file():
        return _parse_sync(raw[1:])
    if raw and raw[0] == "remote" and not Path("remote").is_file():
        return _parse_remote(raw[1:])
    p = argparse.ArgumentParser(
        prog="treenode",
        description=(
            "Hierarchical tree node editor (subcommands: "
            "`clone`, `sync`, `remote`, `export`, `import`)"
        ),
    )
    p.add_argument("path", type=Path, help="SQLite database file (created if missing)")
    p.add_argument("--readonly", action="store_true", help="open read-only")
    p.add_argument("--no-auto-sync", action="store_true",
                   help="disable background auto-sync for remote replicas")
    p.add_argument("--version", action="version", version=f"treenode {__version__}")
    ns = p.parse_args(raw)
    ns.subcommand = None
    return ns


def _parse_clone(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="treenode clone",
        description="Clone a remote database, or choose and open a database from a server URL.",
    )
    p.add_argument("url", help="server URL or a database URL (e.g. https://host/treenode_web/my_lists)")
    p.add_argument("dest", nargs="?", default=None, type=Path,
                   help="local .db file path (default: derived from URL)")
    p.add_argument("--user", "-u", default=None, help="HTTP Basic Auth username")
    p.add_argument("--password", "-p", default=None, help="HTTP Basic Auth password")
    p.add_argument("--ca-cert", default=None, metavar="PATH",
                   help="custom CA certificate (.crt/.pem) for HTTPS verification")
    p.add_argument("--no-save-auth", action="store_true",
                   help="do not save credentials to ~/.config/treenode/remotes.json")
    ns = p.parse_args(argv)
    ns.subcommand = "clone"
    return ns


def _parse_sync(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="treenode sync",
        description="Push pending local edits and pull remote changes for a synced replica.",
    )
    p.add_argument("db", type=Path, help="local replica SQLite database file")
    p.add_argument("--full", action="store_true", help="force a full snapshot pull from server")
    p.add_argument("--user", "-u", default=None, help="HTTP Basic Auth username")
    p.add_argument("--password", "-p", default=None, help="HTTP Basic Auth password")
    p.add_argument("--ca-cert", default=None, metavar="PATH",
                   help="custom CA certificate (.crt/.pem) for HTTPS verification")
    ns = p.parse_args(argv)
    ns.subcommand = "sync"
    return ns


def _parse_remote(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="treenode remote",
        description="Inspect or manage remote sync settings for a local database.",
    )
    p.add_argument("db", type=Path, help="local SQLite database file")
    sub = p.add_subparsers(dest="remote_action")
    sub.add_parser("status", help="show remote sync status (default)")
    su = sub.add_parser("set-url", help="set or update the remote URL")
    su.add_argument("url", help="remote database URL")
    au = sub.add_parser("auth", help="save HTTP Basic Auth credentials and/or CA cert (0600)")
    au.add_argument("--user", "-u", default=None, help="username")
    au.add_argument("--password", "-p", default=None, help="password")
    au.add_argument("--ca-cert", default=None, metavar="PATH",
                    help="custom CA certificate (.crt/.pem) for HTTPS verification")
    au.add_argument("--url", default=None, help="remote URL override")
    sub.add_parser("unlink", help="disconnect from remote (keep local data as standalone DB)")
    ns = p.parse_args(argv)
    ns.subcommand = "remote"
    if not ns.remote_action:
        ns.remote_action = "status"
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
            try:
                sys.stdout.write(payload)
                sys.stdout.flush()
            except BrokenPipeError:
                try:
                    devnull = os.open(os.devnull, os.O_WRONLY)
                    try:
                        os.dup2(devnull, sys.stdout.fileno())
                    finally:
                        os.close(devnull)
                except (OSError, ValueError):
                    pass
                return 0
        else:
            write_text_atomic(Path(out).expanduser(), payload)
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
            try:
                # Unix stdin often uses surrogateescape, which would pass
                # malformed bytes through to the parser or SQLite.
                if hasattr(sys.stdin, "buffer"):
                    data = sys.stdin.buffer.read().decode("utf-8-sig")
                else:
                    data = sys.stdin.read()
            except UnicodeDecodeError as e:
                raise ValidationError("stdin is not valid UTF-8") from e
        else:
            try:
                data = Path(inp).expanduser().read_text(encoding="utf-8-sig")
            except UnicodeDecodeError as e:
                raise ValidationError(f"file is not valid UTF-8: {inp}") from e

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


def _prompt_credentials(url: str, username: str | None = None) -> tuple[str, str]:
    user = username
    if not user:
        sys.stderr.write(f"Username for {url}: ")
        sys.stderr.flush()
        user = input().strip()
    pwd = getpass.getpass(f"Password for {user}@{url}: ")
    return user, pwd


def _run_clone(args: argparse.Namespace) -> int:
    config = load_config()
    try:
        clean_url, emb_u, emb_p = normalize_remote_url(args.url)
        dest = args.dest.expanduser() if args.dest is not None else None
        if dest is not None and (dest.exists() or dest.is_symlink()):
            raise ValidationError(f"destination already exists: {dest}")
        user = args.user if args.user is not None else emb_u
        pwd = args.password if args.password is not None else emb_p
        ca_cert = args.ca_cert or (config.data.get("sync") or {}).get("ca_cert")
        interactive = sys.stdin.isatty()
        if user is not None and pwd is None and interactive:
            pwd = getpass.getpass(f"Password for {user}@{clean_url}: ")

        def authenticated[T](operation: Callable[[], T]) -> T:
            nonlocal user, pwd
            try:
                return operation()
            except SyncAuthError:
                if user is not None or not interactive:
                    raise
                user, pwd = _prompt_credentials(clean_url)
                return operation()

        mounts = None
        if interactive:
            mounts = authenticated(
                lambda: list_remote_mounts(clean_url, username=user, password=pwd, ca_cert=ca_cert)
            )
        if mounts is not None:
            if not mounts:
                raise ValidationError("no available databases on the remote server")
            from treenode.ui.screens.remote_picker import RemotePicker

            name = RemotePicker(mounts).run()
            if name is None:
                return 0
            clean_url = f"{clean_url}/{name}"

        if dest is None:
            dest = Path(default_local_filename(clean_url))
        res = authenticated(lambda: clone_remote(
            clean_url, dest, username=user, password=pwd, ca_cert=ca_cert,
            save_credentials=not args.no_save_auth,
        ))
    except (sqlite3.DatabaseError, TreenodeError, OSError, EOFError, KeyboardInterrupt) as e:
        print(f"treenode clone: {e}", file=sys.stderr)
        return 1

    ro = " [read-only]" if res.readonly else ""
    print(f"cloned {clean_url} -> {dest} (seq {res.seq}{ro})")
    if mounts is not None:
        auth = (user, pwd or "") if user is not None else None
        return _open_tui(
            dest, config, readonly=False, backup_existing=False,
            sync_auth=auth, sync_ca_cert=ca_cert,
        )
    return 0


def _run_sync(args: argparse.Namespace) -> int:
    if not args.db.exists():
        print(f"treenode sync: {args.db}: no such file", file=sys.stderr)
        return 1
    config = load_config()
    try:
        store = Store.open(args.db, readonly=False, undo_depth=config["undo_depth"])
        try:
            info = store.remote_info()
            if info is None:
                print(f"treenode sync: {args.db} is not a remote replica", file=sys.stderr)
                return 1
            user = args.user
            pwd = args.password
            ca_cert = args.ca_cert or config.data.get("sync", {}).get("ca_cert")
            if user is not None and pwd is None and sys.stdin.isatty():
                pwd = getpass.getpass(f"Password for {user}@{info['url']}: ")
            try:
                res = sync_once(
                    store, username=user, password=pwd, ca_cert=ca_cert, force_full=args.full
                )
            except SyncAuthError:
                if user is None and sys.stdin.isatty():
                    user, pwd = _prompt_credentials(info["url"])
                    res = sync_once(
                        store, username=user, password=pwd, ca_cert=ca_cert, force_full=args.full
                    )
                    save_auth(info["url"], user, pwd, ca_cert=args.ca_cert)
                else:
                    raise
        finally:
            store.close()
    except (sqlite3.DatabaseError, TreenodeError, OSError, EOFError, KeyboardInterrupt) as e:
        print(f"treenode sync: {e}", file=sys.stderr)
        return 1

    parts: list[str] = []
    if res.pushed:
        parts.append(f"pushed {res.pushed}")
    if res.pulled_full:
        parts.append("pulled full snapshot")
    elif res.pulled_changes:
        parts.append(f"pulled {res.pulled_changes}")
    summary = ", ".join(parts) if parts else "up to date"
    extra = f" — {len(res.conflicts)} conflict(s), inspect with :conflicts" if res.conflicts else ""
    if res.readonly:
        extra += " [remote read-only]"
    if res.pending:
        extra += f" [{res.pending} pending locally]"
    print(f"synced: {summary} (seq {res.seq}){extra}")
    return 0


def _run_remote(args: argparse.Namespace) -> int:
    if not args.db.exists():
        print(f"treenode remote: {args.db}: no such file", file=sys.stderr)
        return 1
    action = args.remote_action
    try:
        store = Store.open(args.db, readonly=(action == "status"))
        try:
            if action == "status":
                info = store.remote_info()
                if info is None:
                    print(f"{args.db}: standalone local database (no remote configured)")
                    return 0
                has_auth = load_auth(info["url"]) is not None
                ca = load_ca_cert(info["url"])
                print(f"remote:      {info['url']}")
                print(f"client_id:   {info['client_id']}")
                print(f"seq:         {info['seq']}")
                print(f"last_synced: {info['last_synced_at'] or 'never'}")
                print(f"pending:     {info['pending']}")
                print(f"conflicts:   {info['conflicts']}")
                print(f"readonly:    {'yes' if info['readonly'] else 'no'}")
                print(f"auth:        {'configured' if has_auth else 'none'} ({remotes_path()})")
                if ca:
                    print(f"ca_cert:     {ca}")
                return 0
            if action == "set-url":
                clean, emb_u, emb_p = normalize_remote_url(args.url)
                store.set_remote(clean)
                if emb_u is not None:
                    save_auth(clean, emb_u, emb_p or "")
                print(f"remote URL set to {clean}")
                return 0
            if action == "auth":
                info = store.remote_info()
                target_url = args.url or (info["url"] if info else None)
                if not target_url:
                    print("treenode remote auth: no remote URL configured (pass --url)", file=sys.stderr)
                    return 1
                clean, emb_u, emb_p = normalize_remote_url(target_url)
                user = args.user if args.user is not None else emb_u
                pwd = args.password if args.password is not None else emb_p
                ca_cert = args.ca_cert
                if ca_cert is None and (user is None or pwd is None):
                    user, pwd = _prompt_credentials(clean, user)
                elif user is not None and pwd is None:
                    user, pwd = _prompt_credentials(clean, user)
                p = save_auth(clean, user, pwd, ca_cert=ca_cert)
                print(f"saved remote settings for {clean} in {p} (0600)")
                return 0
            if action == "unlink":
                store.clear_remote()
                print(f"unlinked {args.db} from remote")
                return 0
        finally:
            store.close()
    except (sqlite3.DatabaseError, TreenodeError, OSError, EOFError, KeyboardInterrupt) as e:
        print(f"treenode remote: {e}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.subcommand == "export":
        return _run_export(args)
    if args.subcommand == "import":
        return _run_import(args)
    if args.subcommand == "clone":
        return _run_clone(args)
    if args.subcommand == "sync":
        return _run_sync(args)
    if args.subcommand == "remote":
        return _run_remote(args)

    config = load_config()
    if args.no_auto_sync:
        config.data["sync"]["auto"] = False
    return _open_tui(args.path, config, readonly=args.readonly)


def _open_tui(
    path: Path,
    config: Config,
    *,
    readonly: bool = False,
    backup_existing: bool = True,
    sync_auth: tuple[str, str] | None = None,
    sync_ca_cert: str | None = None,
) -> int:
    if readonly and not path.exists():
        print(f"treenode: {path}: no such file", file=sys.stderr)
        return 1
    try:
        existed = path.exists()
        # open first: this takes the single-writer lock (or fails cleanly)
        store = Store.open(path, readonly=readonly, undo_depth=config["undo_depth"])
        if backup_existing and existed and not readonly and config["backup"]["enabled"]:
            backup(path, config["backup"]["keep"], store.conn)
    except sqlite3.DatabaseError as e:
        print(f"treenode: {path}: {e}", file=sys.stderr)
        return 1
    except (TreenodeError, OSError) as e:
        print(f"treenode: {e}", file=sys.stderr)
        return 1

    from treenode.ui.app import TreenodeApp  # imported late: Textual is slow to import

    try:
        TreenodeApp(store, config, sync_auth=sync_auth, sync_ca_cert=sync_ca_cert).run()
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
