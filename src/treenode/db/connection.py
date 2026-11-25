"""Opening SQLite connections and backups."""

import sqlite3
from datetime import datetime
from pathlib import Path


def connect(path: str | Path, readonly: bool = False) -> sqlite3.Connection:
    """Open a connection in manual-transaction mode (we issue BEGIN/COMMIT)."""
    if str(path) == ":memory:":
        conn = sqlite3.connect(":memory:", isolation_level=None)
    elif readonly:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    else:
        conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if not readonly and str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def backup(path: str | Path, keep: int) -> Path | None:
    """Copy an existing database to PATH.bak-YYYYmmdd-HHMMSS using the SQLite
    backup API, keeping only the newest `keep` backups. Returns the new path."""
    path = Path(path)
    if not path.exists() or keep <= 0:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(f"{path.name}.bak-{stamp}")
    src = sqlite3.connect(str(path))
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
        src.close()
    backups = sorted(path.parent.glob(f"{path.name}.bak-*"))
    for old in backups[:-keep]:
        old.unlink(missing_ok=True)
    return dest
