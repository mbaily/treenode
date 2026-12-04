"""Opening SQLite connections and backups."""

import os
import sqlite3
import stat
import tempfile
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


def _list_backups(path: Path) -> list[Path]:
    """Return existing backup files for `path` sorted oldest-to-newest.

    Uses `iterdir()` + literal prefix matching instead of `Path.glob()` so
    database filenames containing `[`, `]`, `*`, or `?` are handled safely.
    """
    prefix = f"{path.name}.bak-"
    found: list[Path] = []
    for entry in path.parent.iterdir():
        name = entry.name
        if not name.startswith(prefix):
            continue
        if name.endswith(("-journal", "-wal", "-shm", ".tmp")):
            continue
        if entry.is_file():
            found.append(entry)
    found.sort(key=lambda p: p.name)
    return found


def _unlink_with_sidecars(p: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            Path(f"{p}{suffix}").unlink(missing_ok=True)
        except OSError:
            pass


def backup(path: str | Path, keep: int, conn: sqlite3.Connection | None = None) -> Path | None:
    """Copy an existing database to PATH.bak-YYYYmmdd-HHMMSS using the SQLite
    backup API, keeping only the newest `keep` backups. Returns the new path.
    Pass an open connection to reuse it.

    Writes atomically via a sibling temporary file + fsync + hard-link/rename
    so crashes or errors never leave a corrupt `.bak-*` file or clobber an
    earlier good backup (even for multiple backups within the same second).
    """
    path = Path(path)
    if not path.exists() or keep <= 0:
        return None
    try:
        src_mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        src_mode = None

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    fd, tmp_str = tempfile.mkstemp(
        prefix=f".{path.name}.bak-",
        suffix=".tmp",
        dir=str(path.parent),
    )
    os.close(fd)
    tmp_path: Path | None = Path(tmp_str)

    own = conn is None
    src = sqlite3.connect(str(path), timeout=BUSY_TIMEOUT) if own else conn
    dest: Path | None = None
    try:
        dst = sqlite3.connect(str(tmp_path), timeout=BUSY_TIMEOUT)
        try:
            src.backup(dst, sleep=0.05)
        finally:
            dst.close()

        if src_mode is not None:
            try:
                os.chmod(tmp_path, src_mode)
            except OSError:
                pass

        # Flush backup bytes to disk before publishing into the backup rotation.
        with open(tmp_path, "rb") as f:
            os.fsync(f.fileno())

        # Publish atomically without clobbering or sorting behind any existing
        # same-second backup (start strictly after the highest existing suffix
        # for `stamp` so rotation never prunes the backup we just created).
        base_prefix = f"{path.name}.bak-{stamp}"
        start_seq = 0
        for existing in _list_backups(path):
            if existing.name == base_prefix:
                start_seq = max(start_seq, 1)
            elif existing.name.startswith(base_prefix + "-"):
                tail = existing.name[len(base_prefix) + 1 :]
                if tail.isdigit():
                    start_seq = max(start_seq, int(tail) + 1)

        for seq in range(start_seq, start_seq + 1000):
            suffix = "" if seq == 0 else f"-{seq:03d}"
            cand = path.with_name(f"{base_prefix}{suffix}")
            try:
                os.link(tmp_path, cand)
            except FileExistsError:
                continue
            except OSError:
                if cand.exists():
                    continue
                os.replace(tmp_path, cand)
                dest = cand
                tmp_path = None
                break
            else:
                os.unlink(tmp_path)
                dest = cand
                tmp_path = None
                break
        if dest is None:
            raise OSError(f"too many backups created in the same second ({stamp})")
    except BaseException:
        if tmp_path is not None:
            _unlink_with_sidecars(tmp_path)
        raise
    finally:
        if own:
            src.close()

    backups = _list_backups(path)
    for old in backups[:-keep]:
        try:
            old.unlink(missing_ok=True)
        except OSError:
            pass
    return dest
