"""Opening SQLite connections and backups."""

import sqlite3
from datetime import datetime
from pathlib import Path

from treenode.errors import TreenodeError


BUSY_TIMEOUT = 5.0  # seconds to wait for another process's write to finish


def connect(path: str | Path, readonly: bool = False) -> sqlite3.Connection:
    """Open a connection in manual-transaction mode (we issue BEGIN/COMMIT).

    Several processes (TUI sessions, the web app) may have the same file open:
    WAL mode lets readers run alongside one writer; writers queue on the
    busy timeout. check_same_thread=False because the web app uses one
    connection from worker threads (always under its own lock)."""
    if str(path) == ":memory:":
        conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
    elif readonly:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=BUSY_TIMEOUT,
                               check_same_thread=False)
    else:
        conn = sqlite3.connect(str(path), isolation_level=None, timeout=BUSY_TIMEOUT,
                               check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if not readonly and str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def backup(path: str | Path, keep: int, conn: sqlite3.Connection | None = None) -> Path | None:
    """Copy an existing database to PATH.bak-YYYYmmdd-HHMMSS using the SQLite
    backup API, keeping only the newest `keep` backups. Returns the new path.
    Pass an open connection to reuse it."""
    path = Path(path)
    if not path.exists() or keep <= 0:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(f"{path.name}.bak-{stamp}")
    own = conn is None
    src = sqlite3.connect(str(path), timeout=BUSY_TIMEOUT) if own else conn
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
