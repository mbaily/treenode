"""The Store: one open database file, its in-memory index, and the undo log.

All mutations happen inside `store.action(label)`, which yields a `Tx`. The
Tx performs row-level insert/update/delete and records each as a reversible
primitive op. When the action completes, the ops are written to the undo log
in the same SQLite transaction as the data change, so the two can never
diverge. Undo/redo simply replay the inverse/forward ops.
"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from treenode.core.index import NodeIndex
from treenode.db.connection import connect
from treenode.db.schema import TABLE_KEYS, ensure_schema, utc_now
from treenode.errors import NotFoundError, ReadOnlyError

DEFAULT_UNDO_DEPTH = 1000


def _q(name: str) -> str:
    return f'"{name}"'


class _Reader:
    conn: sqlite3.Connection

    def read(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(sql, params)]

    def read_one(self, sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
        r = self.conn.execute(sql, params).fetchone()
        return dict(r) if r is not None else None

    def scalar(self, sql: str, params: tuple | list = ()) -> Any:
        r = self.conn.execute(sql, params).fetchone()
        return r[0] if r is not None else None

    def get(self, table: str, pk: dict | int) -> dict[str, Any] | None:
        pk = _pk(table, pk)
        where, vals = _where(table, pk)
        return self.read_one(f"SELECT * FROM {_q(table)} WHERE {where}", vals)


def _pk(table: str, pk: dict | int) -> dict:
    if isinstance(pk, dict):
        return {k: pk[k] for k in TABLE_KEYS[table]}
    (key,) = TABLE_KEYS[table]
    return {key: pk}


def _where(table: str, pk: dict) -> tuple[str, list]:
    keys = TABLE_KEYS[table]
    return " AND ".join(f"{_q(k)} = ?" for k in keys), [pk[k] for k in keys]


class Tx(_Reader):
    """A unit of work inside an action. Every write is recorded for undo."""

    def __init__(self, store: "Store"):
        self.store = store
        self.conn = store.conn
        self.ops: list[dict] = []
        self.now = utc_now()

    @property
    def index(self) -> NodeIndex:
        return self.store.index

    def insert(self, table: str, row: dict) -> int:
        cols = list(row)
        cur = self.conn.execute(
            f"INSERT INTO {_q(table)} ({', '.join(map(_q, cols))}) "
            f"VALUES ({', '.join('?' * len(cols))})",
            [row[c] for c in cols],
        )
        keys = TABLE_KEYS[table]
        pk = {"id": cur.lastrowid} if keys == ("id",) and "id" not in row else _pk(table, row)
        full = self.get(table, pk)
        assert full is not None
        self.ops.append({"t": table, "op": "i", "row": full})
        self.store._index_event(table, "i", full)
        return cur.lastrowid if keys == ("id",) else 0

    def update(self, table: str, pk: dict | int, changes: dict) -> bool:
        pk = _pk(table, pk)
        before = self.get(table, pk)
        if before is None:
            raise NotFoundError(f"{table} {pk} not found")
        new = {k: v for k, v in changes.items() if before[k] != v}
        if not new:
            return False
        old = {k: before[k] for k in new}
        _exec_update(self.conn, table, pk, new)
        self.ops.append({"t": table, "op": "u", "pk": pk, "old": old, "new": new})
        self.store._index_event(table, "u", pk | new)
        return True

    def delete(self, table: str, pk: dict | int) -> dict:
        pk = _pk(table, pk)
        before = self.get(table, pk)
        if before is None:
            raise NotFoundError(f"{table} {pk} not found")
        where, vals = _where(table, pk)
        self.conn.execute(f"DELETE FROM {_q(table)} WHERE {where}", vals)
        self.ops.append({"t": table, "op": "d", "row": before})
        self.store._index_event(table, "d", before)
        return before


def _exec_update(conn: sqlite3.Connection, table: str, pk: dict, values: dict) -> None:
    where, wvals = _where(table, pk)
    sets = ", ".join(f"{_q(k)} = ?" for k in values)
    conn.execute(f"UPDATE {_q(table)} SET {sets} WHERE {where}", [*values.values(), *wvals])


def _exec_insert(conn: sqlite3.Connection, table: str, row: dict) -> None:
    cols = list(row)
    conn.execute(
        f"INSERT INTO {_q(table)} ({', '.join(map(_q, cols))}) VALUES ({', '.join('?' * len(cols))})",
        [row[c] for c in cols],
    )


class Store(_Reader):
    def __init__(self, conn: sqlite3.Connection, *, readonly: bool = False,
                 path: Path | None = None, undo_depth: int = DEFAULT_UNDO_DEPTH):
        self.conn = conn
        self.readonly = readonly
        self.path = path
        self.undo_depth = undo_depth
        self._tx: Tx | None = None
        try:
            ensure_schema(conn, readonly)
            self.index = NodeIndex(conn)
        except BaseException:
            conn.close()  # release the file lock
            raise

    @classmethod
    def open(cls, path: str | Path, *, readonly: bool = False,
             undo_depth: int = DEFAULT_UNDO_DEPTH) -> "Store":
        return cls(connect(path, readonly), readonly=readonly, path=Path(path),
                   undo_depth=undo_depth)

    @classmethod
    def memory(cls, undo_depth: int = DEFAULT_UNDO_DEPTH) -> "Store":
        return cls(connect(":memory:"), undo_depth=undo_depth)

    def close(self) -> None:
        self.conn.close()

    # ---- index sync --------------------------------------------------------

    def _index_event(self, table: str, kind: str, data: dict) -> None:
        if table != "node":
            return
        match kind:
            case "i":
                self.index.on_insert(data)
            case "u":
                self.index.on_update(data["id"], data)
            case "d":
                self.index.on_delete(data["id"])

    # ---- actions -----------------------------------------------------------

    @contextmanager
    def action(self, label: str) -> Iterator[Tx]:
        """Run a user action as one transaction and one undo group.
        Re-entrant: nested actions join the outer one."""
        if self.readonly:
            raise ReadOnlyError()
        if self._tx is not None:
            yield self._tx
            return
        tx = Tx(self)
        self._tx = tx
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield tx
            if tx.ops:
                self._record(label, tx.ops)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            self.index.rebuild()
            raise
        finally:
            self._tx = None

    def set_untracked(self, table: str, pk: dict | int, values: dict) -> None:
        """Write that is deliberately NOT undoable (e.g. fold state)."""
        if self.readonly:
            return
        _exec_update(self.conn, table, _pk(table, pk), values)

    # ---- undo log ----------------------------------------------------------

    def _record(self, label: str, ops: list[dict]) -> None:
        c = self.conn
        c.execute("DELETE FROM undo_op WHERE group_id IN (SELECT id FROM undo_group WHERE undone = 1)")
        c.execute("DELETE FROM undo_group WHERE undone = 1")
        gid = c.execute(
            "INSERT INTO undo_group(label, created_at) VALUES (?, ?)", (label, utc_now())
        ).lastrowid
        c.executemany(
            "INSERT INTO undo_op(group_id, seq, op) VALUES (?, ?, ?)",
            [(gid, i, json.dumps(op)) for i, op in enumerate(ops)],
        )
        self._prune()

    def _prune(self) -> None:
        cutoff = self.scalar(
            "SELECT id FROM undo_group ORDER BY id DESC LIMIT 1 OFFSET ?", (self.undo_depth,)
        )
        if cutoff is not None:
            self.conn.execute("DELETE FROM undo_op WHERE group_id <= ?", (cutoff,))
            self.conn.execute("DELETE FROM undo_group WHERE id <= ?", (cutoff,))

    def _apply(self, op: dict, reverse: bool) -> None:
        table = op["t"]
        kind = op["op"]
        if kind == "u":
            values = op["old"] if reverse else op["new"]
            _exec_update(self.conn, table, op["pk"], values)
            self._index_event(table, "u", op["pk"] | values)
            return
        inserting = (kind == "i") != reverse
        row = op["row"]
        if inserting:
            _exec_insert(self.conn, table, row)
            self._index_event(table, "i", row)
        else:
            where, vals = _where(table, _pk(table, row))
            self.conn.execute(f"DELETE FROM {_q(table)} WHERE {where}", vals)
            self._index_event(table, "d", row)

    def _replay(self, group_id: int, reverse: bool, undone: int) -> None:
        ops = [json.loads(r["op"]) for r in self.read(
            "SELECT op FROM undo_op WHERE group_id = ? ORDER BY seq", (group_id,))]
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for op in reversed(ops) if reverse else ops:
                self._apply(op, reverse)
            self.conn.execute("UPDATE undo_group SET undone = ? WHERE id = ?", (undone, group_id))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            self.index.rebuild()
            raise

    def undo(self) -> str | None:
        """Undo the most recent action. Returns its label, or None."""
        if self.readonly:
            raise ReadOnlyError()
        g = self.read_one("SELECT id, label FROM undo_group WHERE undone = 0 ORDER BY id DESC LIMIT 1")
        if g is None:
            return None
        self._replay(g["id"], reverse=True, undone=1)
        return g["label"]

    def redo(self) -> str | None:
        if self.readonly:
            raise ReadOnlyError()
        g = self.read_one("SELECT id, label FROM undo_group WHERE undone = 1 ORDER BY id ASC LIMIT 1")
        if g is None:
            return None
        self._replay(g["id"], reverse=False, undone=0)
        return g["label"]

    def can_undo(self) -> bool:
        return self.scalar("SELECT 1 FROM undo_group WHERE undone = 0 LIMIT 1") is not None

    def can_redo(self) -> bool:
        return self.scalar("SELECT 1 FROM undo_group WHERE undone = 1 LIMIT 1") is not None

    def undo_history(self) -> list[dict]:
        """All groups, oldest first: {id, label, created_at, undone}."""
        return self.read("SELECT id, label, created_at, undone FROM undo_group ORDER BY id")

    def clear_undo(self) -> None:
        if self.readonly:
            raise ReadOnlyError()
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute("DELETE FROM undo_op")
        self.conn.execute("DELETE FROM undo_group")
        self.conn.execute("COMMIT")
