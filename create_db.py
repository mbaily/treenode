#!/usr/bin/env python3
"""Create a new treenode database in the live data folder and mount it in treenode-web.

    ./create_db.py work                         # /encrypted/web_apps_data/treenode_tui/work.db
    ./create_db.py work.db                      # same
    ./create_db.py work --mount-name office     # serve at …/office/ instead of …/work/
    ./create_db.py work --no-mount              # create the file only (don't mount in web UI)
    ./create_db.py /other/folder/notes.db       # create at an explicit path
    ./create_db.py work --dir ~/notes           # override the default folder

Defaults:
  * bare names are placed in /encrypted/web_apps_data/treenode_tui (or $TREENODE_DATA_DIR);
  * an omitted extension defaults to .db (work -> work.db);
  * if treenode-web is running, the new database is mounted immediately; otherwise
    the database is still created locally and the `treenode-ctl add` command is printed.

Safety:
  * refuses to overwrite any existing .db, -wal, or -shm file;
  * refuses if the target folder does not exist (never creates /encrypted/... on the root fs).
"""

import argparse
import json
import os
import re
import shlex
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_DATA_DIR = Path("/encrypted/web_apps_data/treenode_tui")
SUFFIXES = ("", "-wal", "-shm")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESERVED = {"admin", "static", "api", "local", "auth", "manifest.webmanifest", "sw.js"}

_REPO_SRC = Path(__file__).resolve().parent / "src"
if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))


def family(db: Path) -> list[Path]:
    return [db.with_name(db.name + s) for s in SUFFIXES]


def resolve_target(raw: str, data_dir: Path) -> Path:
    """Resolve a bare name into data_dir, or an explicit path as given, adding .db if needed."""
    text = raw.strip()
    if not text or text in (".", ".."):
        sys.exit(f"create_db: invalid database name {raw!r}")
    has_dir = "/" in text or (os.sep in text) or text.startswith("~")
    if has_dir:
        target = Path(text).expanduser()
    else:
        target = data_dir.expanduser() / text
    if not target.suffix:
        target = target.with_name(target.name + ".db")
    return target.resolve()


def _mount_via_web(url: str, token_file: Path, target: Path, mount_name: str | None) -> dict | None:
    """Ask the running treenode-web server to create and mount `target`.

    Returns the mount description dict on success, or None if the server is not
    running / not configured (missing token file or connection error).
    Exits non-zero if the server explicitly rejects the request (e.g. duplicate mount).
    """
    try:
        token = token_file.read_text().strip()
    except OSError:
        return None
    if not token:
        return None

    body = json.dumps({
        "path": str(target),
        "name": mount_name,
        "create": True,
        "readonly": False,
    }).encode()
    req = urllib.request.Request(
        url.rstrip("/") + "/admin/mounts",
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", e.reason)
        except ValueError:
            msg = e.reason
        sys.exit(f"create_db: web service rejected mount: {msg}")
    except urllib.error.URLError:
        return None


def _create_local(target: Path) -> None:
    from treenode.core.store import Store

    try:
        store = Store.open(target)
        store.close()
    except (OSError, sqlite3.DatabaseError) as e:
        sys.exit(f"create_db: {target}: {e}")


def main(argv: list[str] | None = None) -> int:
    from treenode.web import paths as web_paths

    default_dir = Path(os.environ.get("TREENODE_DATA_DIR") or DEFAULT_DATA_DIR)
    p = argparse.ArgumentParser(
        description="Create a new treenode database in the live data folder",
    )
    p.add_argument(
        "name",
        help="database name (placed in the data folder, .db added if omitted) or explicit path",
    )
    p.add_argument(
        "--dir",
        type=Path,
        default=default_dir,
        help=f"folder for bare database names (default: {default_dir})",
    )
    p.add_argument(
        "--mount-name",
        "-m",
        default=None,
        help="subpath name in treenode-web (default: derived from the file name)",
    )
    p.add_argument(
        "--no-mount",
        action="store_true",
        help="create the database file only, without mounting it in treenode-web",
    )
    p.add_argument(
        "--url",
        default=web_paths.default_url(),
        help="treenode-web local address (default $TREENODE_WEB_URL or "
             f"http://127.0.0.1:{web_paths.DEFAULT_PORT})",
    )
    p.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help=f"treenode-web admin token (default {web_paths.token_file()})",
    )
    args = p.parse_args(argv)

    if args.mount_name is not None:
        if not NAME_RE.match(args.mount_name) or args.mount_name.lower() in RESERVED:
            sys.exit(
                f"create_db: invalid mount name {args.mount_name!r}: "
                "use letters, digits, '.', '_' or '-' (not a reserved name)"
            )

    target = resolve_target(args.name, args.dir)

    if not target.parent.is_dir():
        hint = " (is /encrypted mounted?)" if str(target.parent).startswith("/encrypted") else ""
        sys.exit(f"create_db: folder {target.parent} does not exist{hint}")

    if target.is_dir():
        sys.exit(f"create_db: {target} is a directory")

    clash = [str(t) for t in family(target) if t.exists()]
    if clash:
        sys.exit("create_db: refusing to overwrite: " + ", ".join(clash))

    quoted = shlex.quote(str(target))
    mount_arg = f" {shlex.quote(args.mount_name)}" if args.mount_name else ""

    mounted: dict | None = None
    if not args.no_mount:
        tf = args.token_file or web_paths.token_file()
        mounted = _mount_via_web(args.url, tf, target, args.mount_name)

    if mounted is not None:
        print(f"created {target}")
        print(f"mounted {mounted['url']} -> {mounted['path']}  [{mounted.get('nodes', 0)} node(s)]")
    else:
        _create_local(target)
        print(f"created {target}")
        if args.no_mount:
            print(f"to serve in treenode-web: treenode-ctl add {quoted}{mount_arg}")
        else:
            print("note: treenode-web is not running (not mounted); to mount it later:")
            print(f"  treenode-ctl add {quoted}{mount_arg}")

    print(f"open in TUI: treenode {quoted}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
