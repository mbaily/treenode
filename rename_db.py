#!/usr/bin/env python3
"""Rename a treenode database together with its -wal and -shm files.

    ./rename_db.py treenode.db my_lists.db          # same folder
    ./rename_db.py treenode.db my_lists             # same: the old extension is kept
    ./rename_db.py ~/notes/a.db ~/archive/b.db      # or any path
    ./rename_db.py treenode.db my_lists.db --remount   # also re-point the web service

Safety:
  * refuses if any process has the database open (web service, TUI, sqlite3…);
  * refuses if any target file already exists;
  * first folds the -wal into the main file (checkpoint), so normally only the
    single .db file is left to move; whatever -wal/-shm files remain are moved
    with it, so no committed change is ever separated from its database.
Uses only the Python standard library.
"""

import argparse
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

SUFFIXES = ("", "-wal", "-shm")


def family(db: Path) -> list[Path]:
    return [db.with_name(db.name + s) for s in SUFFIXES]


def processes_using(paths: list[Path]) -> list[str]:
    """Processes with any of these files open (Linux /proc scan)."""
    wanted = {str(p.resolve()) for p in paths}
    users = []
    proc = Path("/proc")
    if not proc.is_dir():
        return users
    for pid_dir in proc.iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            for fd in (pid_dir / "fd").iterdir():
                try:
                    if os.readlink(fd) in wanted:
                        cmd = (pid_dir / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                            errors="replace").strip()
                        users.append(f"pid {pid_dir.name}: {cmd[:100]}")
                        break
                except OSError:
                    continue
        except OSError:  # other users' processes, or it exited
            continue
    return users


def checkpoint(db: Path) -> None:
    """Fold the write-ahead log into the main file; on close SQLite removes
    the -wal/-shm files."""
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        conn.close()


def move_across(pairs: list[tuple[Path, Path]]) -> None:
    """Move to another filesystem: copy every file (to a temporary name, synced
    to disk), then put them all in place, and only then remove the originals.
    An interruption leaves the originals untouched."""
    tmps = []
    try:
        for src, dst in pairs:
            tmp = dst.with_name(f".{dst.name}.moving")
            shutil.copy2(src, tmp)
            with open(tmp, "rb") as f:
                os.fsync(f.fileno())
            tmps.append((tmp, dst))
        for tmp, dst in tmps:
            tmp.rename(dst)
        dirfd = os.open(pairs[0][1].parent, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    except BaseException:
        for tmp, dst in tmps:
            tmp.unlink(missing_ok=True)
        raise
    for src, _ in pairs:
        src.unlink()


def web_mounts(db: Path) -> list[str]:
    """Names under which the treenode web service serves this file."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    f = Path(base) / "treenode" / "web-mounts.json"
    try:
        mounts = json.loads(f.read_text())["mounts"]
    except (OSError, ValueError, KeyError):
        return []
    return [m["name"] for m in mounts if Path(m.get("path", "")) == db]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Rename a treenode .db file with its -wal/-shm files")
    p.add_argument("old", type=Path, help="existing database file")
    p.add_argument("new", type=Path, help="new name; a bare name stays in the same folder and "
                   "keeps the old extension if it has none (my_lists -> my_lists.db)")
    p.add_argument("--no-checkpoint", action="store_true",
                   help="move the files as they are, without folding the -wal in first")
    p.add_argument("--remount", action="store_true",
                   help="if the web service serves the old file, re-point it to the new one")
    args = p.parse_args(argv)

    old = args.old.expanduser().resolve()
    new = args.new.expanduser()
    if new.parent == Path("."):        # bare name: same folder as the old file
        new = old.with_name(new.name)
    if not new.suffix and old.suffix:  # "my_lists" -> "my_lists.db"
        new = new.with_name(new.name + old.suffix)
    new = new.resolve()

    if not old.is_file():
        sys.exit(f"rename_db: {old} does not exist")
    if new == old:
        sys.exit("rename_db: old and new names are the same")
    if not new.parent.is_dir():
        sys.exit(f"rename_db: folder {new.parent} does not exist")
    clash = [str(t) for t in family(new) if t.exists()]
    if clash:
        sys.exit("rename_db: refusing to overwrite: " + ", ".join(clash))
    busy = processes_using(family(old))
    if busy:
        sys.exit("rename_db: the database is open — close these first:\n  " + "\n  ".join(busy)
                 + "\n(web service: ./web_stop.sh)")

    if not args.no_checkpoint:
        try:
            checkpoint(old)
        except sqlite3.DatabaseError as e:
            sys.exit(f"rename_db: {old}: {e}")

    pairs = [(s, d) for s, d in zip(family(old), family(new)) if s.exists()]
    if all(os.stat(s).st_dev == os.stat(new.parent).st_dev for s, _ in pairs):
        for src, dst in pairs:
            src.rename(dst)          # same filesystem: atomic per file
    else:
        move_across(pairs)
    moved = [d.name for _, d in pairs]
    print(f"moved {old} -> {new}  ({', '.join(moved)})")

    names = web_mounts(old)
    if names:
        if args.remount:
            from treenode.web import ctl  # needs the repo's environment (uv run)
            for n in names:
                ctl.main(["remove", n])
                ctl.main(["add", str(new), n])
        else:
            print("The web service serves the old path; to re-point it (service running):")
            for n in names:
                print(f"  treenode-ctl remove {n} && treenode-ctl add {new} {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
