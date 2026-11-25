"""Opening SQLite connections and backups."""

import sqlite3
from datetime import datetime
from pathlib import Path

from treenode.errors import TreenodeError


class LockedError(TreenodeError):
    pass


def connect(path: str | Path, readonly: bool = False) -> sqlite3.Connection:
    """Open a connection in manual-transaction mode (we issue BEGIN/COMMIT)."""
    if str(path) == ":memory:":
        conn = sqlite3.connect(":memory:", isolation_level=None)
    elif readonly:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=1.0)
    else:
        conn = sqlite3.connect(str(path), isolation_level=None, timeout=1.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        if not readonly and str(path) != ":memory:":
            # One editor per file: the in-memory index and undo state assume
            # nobody else writes. EXCLUSIVE keeps the lock until close.
            conn.execute("PRAGMA locking_mode = EXCLUSIVE")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("COMMIT")
        elif readonly:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.OperationalError as e:
        conn.close()
        if "locked" in str(e) or "busy" in str(e):
            raise LockedError(f"{path} is open in another treenode (or locked)") from None
        raise
    return conn


def backup(path: str | Path, keep: int, conn: sqlite3.Connection | None = None) -> Path | None:
    """Copy an existing database to PATH.bak-YYYYmmdd-HHMMSS using the SQLite
    backup API, keeping only the newest `keep` backups. Returns the new path.
    Pass the open connection when the file is already open (it holds an
    exclusive lock, so a second connection could not read it)."""
    path = Path(path)
    if not path.exists() or keep <= 0:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(f"{path.name}.bak-{stamp}")
    own = conn is None
    src = sqlite3.connect(str(path), timeout=1.0) if own else conn
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        except BaseException:
            dst.close()
            dest.unlink(missing_ok=True)
            raise
        finally:
            dst.close()
    finally:
        if own:
            src.close()
    backups = sorted(path.parent.glob(f"{path.name}.bak-*"))
    for old in backups[:-keep]:
        old.unlink(missing_ok=True)
    return dest
