"""`treenode-web [PATH.db] [--name NAME] [--host H] [--port P] [--root-path /prefix]`

Serves every database mounted with `treenode-ctl add` at /<name>/ (restored
from ~/.config/treenode/web-mounts.json). PATH, if given, is mounted too
(under NAME, default: the file name) unless that file is already mounted.
"""

import argparse
import ipaddress
import socket
import sys
from pathlib import Path

from treenode import __version__
from treenode.config import load_config
from treenode.errors import TreenodeError
from treenode.web import paths
from treenode.web.toasts import list_toasts, sync_toasts_file


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(socket.gethostbyname(host)).is_loopback
    except (OSError, ValueError):
        return False


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="treenode-web", description="Web UI for treenode databases")
    p.add_argument("path", type=Path, nargs="?", help="also mount this database")
    p.add_argument("--name", help="subpath name for PATH (default: its file name)")
    p.add_argument("--create", action="store_true", help="create PATH if it does not exist")
    p.add_argument("--readonly", action="store_true", help="mount PATH read-only")
    p.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=paths.DEFAULT_PORT)
    p.add_argument("--root-path", default="",
                   help="public path prefix if not given by X-Forwarded-Prefix, e.g. /treenode_web")
    p.add_argument("--token-file", type=Path, default=None,
                   help=f"admin token for treenode-ctl (default {paths.token_file()})")
    p.add_argument("--auth-secret-file", type=Path, default=None,
                   help=f"HMAC signing key for persistent web sessions (default {paths.auth_secret_file()})")
    p.add_argument("--mounts-file", type=Path, default=None,
                   help=f"saved name -> file mappings (default {paths.mounts_file()})")
    p.add_argument("--write-stats", action="store_true",
                   help="show on the databases page how much the browser app has written to the "
                        "device's local storage (IndexedDB/localStorage), to watch flash wear")
    p.add_argument("--debug-api", action="store_true",
                   help="expose window.treenode in the browser console: the app's editing client, "
                        "a storage write probe and storage usage (see frontend/src/lib/debug.ts)")
    p.add_argument("--toasts-file", type=Path, default=None,
                   help=f"which toasts the web app shows (default {paths.toasts_file()}); "
                        "created and kept up to date at startup")
    p.add_argument("--list-toasts", action="store_true",
                   help="list the web app's toasts, marking those switched off, and exit")
    p.add_argument("--version", action="version", version=f"treenode-web {__version__}")
    args = p.parse_args(argv)
    config = load_config()
    tfile = args.toasts_file or paths.toasts_file()
    if args.list_toasts:
        print(list_toasts(tfile))
        return 0
    toasts_off, toast_warnings = sync_toasts_file(tfile)
    for w in [*config.warnings, *toast_warnings]:
        print(f"treenode-web: warning: {w}", file=sys.stderr)
    token = paths.ensure_token(args.token_file or paths.token_file())
    auth_secret = paths.ensure_token(args.auth_secret_file or paths.auth_secret_file())

    from treenode.web.server import create_server

    server = create_server(root_path=args.root_path, token=token,
                           auth_secret=auth_secret,
                           mounts_file=args.mounts_file or paths.mounts_file(),
                           default_currency=config["default_currency"],
                           undo_depth=config["undo_depth"],
                           write_stats=args.write_stats,
                           debug_api=args.debug_api,
                           toasts_off=toasts_off)
    reg = server.registry
    for problem in reg.restore():
        print(f"treenode-web: warning: {problem}", file=sys.stderr)
    if args.path is not None:
        target = args.path.expanduser().resolve()
        if not any(e.path == target for e in reg.mounts.values()):
            try:
                reg.add(target, args.name, create=args.create, readonly=args.readonly)
            except TreenodeError as e:
                print(f"treenode-web: {e}", file=sys.stderr)
                return 1
    for e in reg.mounts.values():
        state = f"error: {e.error}" if e.error else ("read-only" if e.readonly else "ok")
        print(f"treenode-web: /{e.name}/ -> {e.path} ({state})", file=sys.stderr)
    if not reg.mounts:
        print("treenode-web: no databases mounted — use: treenode-ctl add PATH [NAME]",
              file=sys.stderr)
    if not _is_loopback(args.host):
        print(f"treenode-web: WARNING: listening on {args.host} — the web UI has no login of its "
              "own; put it behind an authenticating proxy.", file=sys.stderr)

    import uvicorn

    print(f"treenode-web: listening on http://{args.host}:{args.port}/", file=sys.stderr)
    try:
        uvicorn.run(server, host=args.host, port=args.port, root_path=args.root_path,
                    log_level="warning", proxy_headers=False)
    finally:
        reg.close_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())
