"""The Store: one open database file, its in-memory index, and the undo log.

All mutations happen inside `store.action(label)`, which yields a `Tx`. The
Tx performs row-level insert/update/delete and records each as a reversible
primitive op. When the action completes, the ops are written to the undo log
in the same SQLite transaction as the data change, so the two can never
diverge. Undo/redo simply replay the inverse/forward ops.
"""

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from treenode.core.index import NodeIndex
from treenode.db.connection import connect
from treenode.db.schema import TABLE_KEYS, ensure_schema, monotonic_utc_now, observe_utc, utc_now
from treenode.errors import NotFoundError, ReadOnlyError, TreenodeError

DEFAULT_UNDO_DEPTH = 1000
MAX_SYNC_LOG = 50_000
MAX_EVENT_NODES = 20
_NODE_LWW_COLS = ("favourite", "name", "notes", "type_id", "parent_id", "position", "deleted_at")
_TYPE_LWW_COLS = ("name", "icon", "color", "child_type_id", "parent_id", "position")
# Lists with one LWW key per row, plus `{prefix}:{id}:position` for reordering:
# moving one entry renumbers the others, which is not an edit of them.
LIST_LWW_PREFIXES = {"bookmark": "bm", "saved_search": "ss", "voice_readout": "vr", "planner_context": "pc"}


def _q(name: str) -> str:
    return f'"{name}"'


def position_only(op: dict) -> bool:
    """Does this row op only change where the row is among its siblings?"""
    return op["op"] == "u" and (op["old"].keys() | op["new"].keys()) == {"position"}


def renumbered_tables(ops: list[dict]) -> set[str]:
    """Tree tables whose position-only ops merely make room for a row that was
    placed by another op. Alone, such ops are the edit itself (a sort).
    `ops._attach` always records parent_id for the row it places."""
    return {op["t"] for op in ops if op["t"] in ("node", "type") and not position_only(op)}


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


# How far ahead of the server's clock a client edit's timestamp may be and
# still be used for row stamps (created_at, modified_at, ...).
MAX_CLIENT_CLOCK_AHEAD = timedelta(minutes=5)


def row_stamp(edit_ts: str, now: str) -> str:
    """Row timestamp for an edit synced from a client: the edit's own timestamp
    (normalized, 27-char UTC), so the client's optimistic rows and the server's
    rows are identical and the client need not store them twice. Falls back to
    the server's `now` if edit_ts is unparsable or too far in the future."""
    try:
        s = edit_ts.strip()
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        server = datetime.fromisoformat(now[:-1] + "+00:00")
    except ValueError:
        return now
    if dt > server + MAX_CLIENT_CLOCK_AHEAD:
        return now
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


class Tx(_Reader):
    """A unit of work inside an action. Every write is recorded for undo."""

    def __init__(self, store: "Store"):
        self.store = store
        self.conn = store.conn
        self.ops: list[dict] = []
        self.sync_ops: list[tuple[str, dict[str, Any]]] = []
        self.sync_claims: dict[str, tuple[str, dict]] = {}
        self._suppress_sync_depth = 0
        self.now = monotonic_utc_now()

    @property
    def index(self) -> NodeIndex:
        return self.store.index

    def claim_lww(self, key: str, table: str, pk: dict | int) -> None:
        """Publish a winning write even if its value already matches.

        These are sync metadata only. They never create undo or event entries.
        """
        self.sync_claims[key] = (table, _pk(table, pk))

    def emit_sync(self, op_type: str, payload: dict[str, Any]) -> None:
        """Queue a high-level sync op to be persisted to `sync_outbox` on commit
        (no-op on standalone local DBs or while suppressed)."""
        if self.store.is_replica and self._suppress_sync_depth == 0 and not self.store._suppress_outbox:
            self.sync_ops.append((op_type, payload))

    @contextmanager
    def suppress_sync(self) -> Iterator[None]:
        """Suppress inner `emit_sync` calls when an outer op emits one combined op."""
        self._suppress_sync_depth += 1
        try:
            yield
        finally:
            self._suppress_sync_depth -= 1

    def insert(self, table: str, row: dict) -> int:
        keys = TABLE_KEYS[table]
        if (
            self.store.is_replica
            and not self.store._suppress_outbox
            and keys == ("id",)
            and "id" not in row
        ):
            row = {**row, "id": self.store._alloc_temp_id()}
        cols = list(row)
        cur = self.conn.execute(
            f"INSERT INTO {_q(table)} ({', '.join(map(_q, cols))}) "
            f"VALUES ({', '.join('?' * len(cols))})",
            [row[c] for c in cols],
        )
        pk = {"id": cur.lastrowid} if keys == ("id",) and "id" not in row else _pk(table, row)
        full = self.get(table, pk)
        assert full is not None
        self.ops.append({"t": table, "op": "i", "row": full})
        self.store._index_event(table, "i", full)
        return full["id"] if keys == ("id",) else 0

    def update(self, table: str, pk: dict | int, changes: dict,
               always: tuple[str, ...] = ()) -> bool:
        """Record changed columns; `always` columns are recorded even when
        unchanged, so undo/redo can verify them (concurrent sessions)."""
        pk = _pk(table, pk)
        before = self.get(table, pk)
        if before is None:
            raise NotFoundError(f"{table} {pk} not found")
        new = {k: v for k, v in changes.items() if before[k] != v}
        if not new:
            return False
        new |= {k: changes[k] for k in always if k in changes}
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


class ConflictError(TreenodeError):
    """Undo/redo refused because the rows were changed by someone else since."""


# Columns ignored when checking for conflicting edits: fold state is not
# undoable and may be changed freely by any session; sibling positions are
# an ordering hint that is renumbered after every undo/redo (other sessions
# adding or removing siblings must not block undo).
_NO_CONFLICT = {"expanded", "position"}

DEFAULT_SESSION = "tui"
_ORDERED = ("node", "type")


class Store(_Reader):
    """One open database file.

    Several Stores (in several processes: TUI sessions, the web app) may have
    the same file open and edit it simultaneously:

    * every action runs in BEGIN IMMEDIATE, and first re-syncs the in-memory
      index if another connection committed since (PRAGMA data_version), so
      ops always validate against current data;
    * undo/redo are per *session* (`self.session`), and an undo/redo whose
      rows were changed elsewhere since is refused with ConflictError;
    * `sync()` lets a UI poll for outside changes; `version` increases on
      every change this Store sees (its own or others')."""

    def __init__(self, conn: sqlite3.Connection, *, readonly: bool = False,
                 path: Path | None = None, undo_depth: int = DEFAULT_UNDO_DEPTH,
                 session: str = DEFAULT_SESSION):
        self.conn = conn
        self.readonly = readonly
        self.path = path
        self.undo_depth = undo_depth
        self.session = session
        self.version = 0
        self._tx: Tx | None = None
        self._suppress_outbox = False
        self._write_depth = 0
        self._is_replica = False
        try:
            ensure_schema(conn, readonly)
            # The initial data_version must describe the same snapshot as
            # the index. Otherwise a commit during open can go unseen forever.
            with self.read_snapshot():
                self._data_version = self._dv()
                self._is_replica = self._load_is_replica()
                self._observe_remote_clock()
                self.index = NodeIndex(conn)
        except BaseException:
            conn.close()
            raise

    @classmethod
    def open(cls, path: str | Path, *, readonly: bool = False,
             undo_depth: int = DEFAULT_UNDO_DEPTH, session: str = DEFAULT_SESSION) -> "Store":
        return cls(connect(path, readonly), readonly=readonly, path=Path(path),
                   undo_depth=undo_depth, session=session)

    @classmethod
    def memory(cls, undo_depth: int = DEFAULT_UNDO_DEPTH, session: str = DEFAULT_SESSION) -> "Store":
        return cls(connect(":memory:"), undo_depth=undo_depth, session=session)

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def as_session(self, session: str) -> Iterator[None]:
        """Temporarily act as another session (the web app shares one Store
        between browser sessions, under its own lock)."""
        old, self.session = self.session, session
        try:
            yield
        finally:
            self.session = old

    # ---- outside changes -----------------------------------------------------

    def _dv(self) -> int:
        return self.conn.execute("PRAGMA data_version").fetchone()[0]

    def sync(self) -> bool:
        """Pick up changes committed by other connections. Returns True if
        there were any (the index has then been rebuilt)."""
        if self._tx is not None:
            return False
        return self._sync()

    def _sync(self) -> bool:
        dv = self._dv()
        if dv == self._data_version:
            return False
        self._data_version = dv
        self._is_replica = self._load_is_replica()
        self._observe_remote_clock()
        self.index.rebuild()
        self.version += 1
        return True

    @contextmanager
    def read_snapshot(self, *, sync: bool = False) -> Iterator[None]:
        """Keep related SQL reads on one SQLite snapshot.

        When `sync=True`, acquires the SQLite read snapshot immediately and
        rebuilds `self.index` against that exact snapshot if another connection
        has committed since the last sync, guaranteeing that `self.index` and
        every SQL read inside the block observe the same committed state.
        """
        if self.conn.in_transaction:
            if sync and self._tx is None:
                self._sync()
            yield
            return
        self.conn.execute("BEGIN")
        try:
            # BEGIN is deferred until the first table read; read `meta` now so
            # SQLite pins the WAL read mark before `_sync()` checks data_version.
            self.conn.execute("SELECT 1 FROM meta LIMIT 1").fetchone()
            if sync:
                self._sync()
            yield
        finally:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")

    # ---- replica metadata & outbox -----------------------------------------

    def _load_is_replica(self) -> bool:
        val = self.scalar("SELECT value FROM meta WHERE key = 'remote_url'")
        return bool(val and str(val).strip())

    def _observe_remote_clock(self) -> None:
        """Stamp edits here after everything pulled, by any process, before a restart too."""
        if self._is_replica and (seen := self.meta_get("remote_clock")):
            observe_utc(seen)

    @property
    def is_replica(self) -> bool:
        return self._is_replica

    def meta_get(self, key: str, default: str | None = None) -> str | None:
        val = self.scalar("SELECT value FROM meta WHERE key = ?", (key,))
        return str(val) if val is not None else default

    def _meta_set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def _meta_del(self, key: str) -> None:
        self.conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    @property
    def remote_readonly(self) -> bool:
        return self.is_replica and self.meta_get("remote_readonly") == "1"

    def _check_remote_writable(self) -> None:
        if self.remote_readonly:
            raise ReadOnlyError("remote database is read-only — sync again when writable")

    def remote_url(self) -> str | None:
        val = self.meta_get("remote_url")
        return val.strip() if val and val.strip() else None

    def resolve_entity_id(self, kind: str, entity_id: int) -> int:
        """Follow a replica ID change across a prompt or a suspended screen."""
        if not self.is_replica or entity_id >= 0:
            return entity_id
        return self.scalar(
            "SELECT server_id FROM sync_id_map WHERE client_id = "
            "(SELECT value FROM meta WHERE key = 'remote_client_id') "
            "AND entity_kind = ? AND client_uid = ?", (kind, str(entity_id))
        ) or entity_id

    def remapped_node_ids(self, ids: Iterable[int]) -> dict[int, int]:
        """Resolve replaced temporary IDs against this connection's current index."""
        if not self.is_replica:
            return {}
        missing = {str(i) for i in ids if i < 0 and i not in self.index}
        if not missing:
            return {}
        rows = self.read(
            "SELECT client_uid, server_id FROM sync_id_map "
            "WHERE client_id = (SELECT value FROM meta WHERE key = 'remote_client_id') "
            "AND entity_kind = 'node' AND client_uid IN (SELECT value FROM json_each(?))",
            (json.dumps(list(missing)),),
        )
        return {int(row["client_uid"]): row["server_id"] for row in rows if row["server_id"] in self.index}

    def resolve_node_ids(self, ids: list[int]) -> list[int]:
        remapped = self.remapped_node_ids(ids)
        return [remapped.get(i, i) for i in ids] if remapped else ids

    def remote_info(self) -> dict[str, Any] | None:
        url = self.remote_url()
        if not url:
            return None
        return {
            "url": url,
            "file_uuid": self.meta_get("remote_file_uuid") or "",
            "seq": int(self.meta_get("remote_seq", "0") or "0"),
            "client_id": self.meta_get("remote_client_id") or "",
            "last_synced_at": self.meta_get("remote_last_synced_at"),
            "need_full_pull": self.meta_get("remote_need_full_pull") == "1",
            "readonly": self.meta_get("remote_readonly") == "1",
            "pending": self.outbox_count(),
            "conflicts": self.conflict_count(),
        }

    def set_remote(self, url: str, *, client_id: str | None = None) -> None:
        """Mark (or update) this database as a replica of `url`."""
        if self.readonly:
            raise ReadOnlyError()
        clean = url.strip().rstrip("/")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._meta_set("remote_url", clean)
            if client_id or not self.meta_get("remote_client_id"):
                self._meta_set("remote_client_id", client_id or str(uuid.uuid4()))
            if self.meta_get("remote_next_temp_id") is None:
                self._meta_set("remote_next_temp_id", "-1")
            if self.meta_get("remote_seq") is None:
                self._meta_set("remote_seq", "0")
            self.conn.execute("COMMIT")
            self._is_replica = True
            self.version += 1
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def clear_remote(self) -> None:
        """Convert this replica back into a standalone local database."""
        if self.readonly:
            raise ReadOnlyError()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("DELETE FROM sync_id_map WHERE client_id = ?", (self.meta_get("remote_client_id"),))
            for k in (
                "remote_url", "remote_file_uuid", "remote_seq", "remote_client_id",
                "remote_next_temp_id", "remote_last_synced_at", "remote_need_full_pull",
                "remote_readonly", "remote_clock",
            ):
                self._meta_del(k)
            self.conn.execute("DELETE FROM sync_outbox")
            self.conn.execute("COMMIT")
            self._is_replica = False
            self.version += 1
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _alloc_temp_id(self) -> int:
        """Allocate the next negative temporary ID (must run inside an active write tx)."""
        raw = self.meta_get("remote_next_temp_id", "-1")
        tid = int(raw) if raw is not None else -1
        if tid >= 0:
            tid = -1
        self._meta_set("remote_next_temp_id", str(tid - 1))
        return tid

    def enqueue_outbox_op(
        self,
        op_type: str,
        payload: dict[str, Any],
        *,
        ts: str | None = None,
        undo_group_id: int | None = None,
    ) -> str:
        """Insert one op into `sync_outbox` (must run inside an active write tx)."""
        op_id = str(uuid.uuid4())
        op_ts = ts or monotonic_utc_now()
        self.conn.execute(
            "INSERT INTO sync_outbox(op_id, op_type, ts, payload_json, undo_group_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                op_id,
                op_type,
                op_ts,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                undo_group_id,
            ),
        )
        return op_id

    def outbox_count(self) -> int:
        return int(self.scalar("SELECT COUNT(*) FROM sync_outbox") or 0)

    def conflict_count(self) -> int:
        return int(self.scalar("SELECT COUNT(*) FROM sync_conflict") or 0)

    def list_conflicts(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.read(
            "SELECT id, created_at, op_id, op_type, reason, payload_json "
            "FROM sync_conflict ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"])
            except ValueError:
                payload = {}
            out.append({
                "id": r["id"],
                "created_at": r["created_at"],
                "op_id": r["op_id"],
                "op_type": r["op_type"],
                "reason": r["reason"],
                "payload": payload,
            })
        return out

    def dismiss_conflict(self, conflict_id: int) -> bool:
        if self.readonly:
            raise ReadOnlyError()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self.conn.execute("DELETE FROM sync_conflict WHERE id = ?", (conflict_id,))
            self.conn.execute("COMMIT")
            if cur.rowcount:
                self.version += 1
            return cur.rowcount > 0
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def clear_conflicts(self) -> int:
        if self.readonly:
            raise ReadOnlyError()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self.conn.execute("DELETE FROM sync_conflict")
            self.conn.execute("COMMIT")
            if cur.rowcount:
                self.version += 1
            return cur.rowcount
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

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

    def file_uuid(self) -> str:
        return self.scalar("SELECT value FROM meta WHERE key = 'file_uuid'") or ""

    def sync_seq(self) -> int:
        return self.scalar("SELECT MAX(seq) FROM sync_change") or 0

    # ---- actions -----------------------------------------------------------

    @contextmanager
    def _write_transaction(self) -> Iterator[None]:
        """An immediate write, or a savepoint inside another such write.

        A received sync operation must commit its edits and its idempotency
        receipt together. Inner actions still need rollback for domain errors.
        SQLite resolves a repeated savepoint name to the innermost one.
        """
        nested = self._write_depth > 0
        self.conn.execute("SAVEPOINT tn_write" if nested else "BEGIN IMMEDIATE")
        self._write_depth += 1
        try:
            yield
            self.conn.execute("RELEASE tn_write" if nested else "COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                if nested:
                    self.conn.execute("ROLLBACK TO tn_write")
                    self.conn.execute("RELEASE tn_write")
                else:
                    self.conn.execute("ROLLBACK")
            self.index.rebuild()
            raise
        finally:
            self._write_depth -= 1

    @contextmanager
    def action(self, label: str, *, lww_ts: str | None = None,
               lww_writer: str | None = None, client_id: str | None = None,
               full_sync_marker: bool = False) -> Iterator[Tx]:
        """Run a user action as one transaction and one undo group.
        Re-entrant: nested actions join the outer one."""
        if self.readonly:
            raise ReadOnlyError()
        if self._tx is not None:
            yield self._tx
            return
        tx = Tx(self)
        if lww_ts:
            tx.now = row_stamp(lww_ts, tx.now)
        with self._write_transaction():
            self._tx = tx
            try:
                # we hold the write lock: now see everyone's commits
                if self._sync() and lww_ts is None:
                    tx.now = monotonic_utc_now()  # after any edit just seen
                self._check_remote_writable()
                yield tx
                if tx.ops:
                    gid = self._record(label, tx.ops)
                if tx.ops or tx.sync_claims:
                    self._record_sync(
                        tx.ops, claims=tx.sync_claims,
                        ts=lww_ts or tx.now,
                        writer=lww_writer or self.session,
                        client_id=client_id,
                        full_sync_marker=full_sync_marker,
                    )
                if tx.ops:
                    self._record_event(label, tx.ops, ts=lww_ts or tx.now)
                    if self.is_replica and not self._suppress_outbox:
                        if tx.sync_ops:
                            for op_type, payload in tx.sync_ops:
                                self.enqueue_outbox_op(
                                    op_type, payload, ts=tx.now, undo_group_id=gid
                                )
                        else:
                            self.enqueue_outbox_op(
                                "tx.replay",
                                {"label": label, "reverse": False, "ops": tx.ops},
                                ts=tx.now,
                                undo_group_id=gid,
                            )
                elif self.is_replica and not self._suppress_outbox and tx.sync_ops:
                    for op_type, payload in tx.sync_ops:
                        self.enqueue_outbox_op(op_type, payload, ts=tx.now)
            finally:
                self._tx = None
        if tx.ops:
            self.version += 1

    def _record_sync_row(self, table: str, op: str, pk: dict, row: dict | None,
                         *, ts: str | None = None, client_id: str | None = None) -> None:
        """Append a single sync_change row (for non-undo tables like db_snapshot)."""
        now = ts or utc_now()
        pk_json = json.dumps(pk, sort_keys=True, separators=(",", ":"))
        row_json = json.dumps(row, ensure_ascii=False, separators=(",", ":")) if row is not None else None
        cur = self.conn.execute(
            "INSERT INTO sync_change(table_name, op, pk_json, row_json, client_id, ts) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (table, op, pk_json, row_json, client_id, now),
        )
        self._maybe_prune_sync(cur.lastrowid or 0)

    def _record_sync(self, ops: list[dict], *, ts: str, writer: str,
                     client_id: str | None = None, full_sync_marker: bool = False,
                     replaying: bool = False, reverse: bool = False, renumbered: bool = False,
                     claims: dict[str, tuple[str, dict]] | None = None) -> None:
        """Record coalesced row deltas in `sync_change` and field-level timestamps in `sync_lww`.

        renumbered: these ops only close gaps between siblings. Clients need
        the rows, but nobody chose the positions, so they get no timestamp."""
        c = self.conn
        if full_sync_marker:
            # Whole-DB replace: clear stale LWW entries so restored state takes `ts`,
            # and emit one marker telling pulling clients to do a clean full resync.
            c.execute("DELETE FROM sync_lww")
            cur = c.execute(
                "INSERT INTO sync_change(table_name, op, pk_json, row_json, client_id, ts) "
                "VALUES ('__full__', 'u', '{}', NULL, ?, ?)",
                (client_id, ts),
            )
            self._maybe_prune_sync(cur.lastrowid or 0)
        else:
            touched: dict[tuple[str, str], tuple[str, dict]] = {}
            op_iter = reversed(ops) if (replaying and reverse) else ops
            for op in op_iter:
                table = op["t"]
                kind = op["op"]
                if replaying and reverse:
                    eff_kind = "d" if kind == "i" else ("i" if kind == "d" else "u")
                else:
                    eff_kind = kind
                pk = op["pk"] if kind == "u" else _pk(table, op["row"])
                pk_json = json.dumps(pk, sort_keys=True, separators=(",", ":"))
                key = (table, pk_json)
                if key not in touched:
                    touched[key] = (eff_kind, pk)

            # A write of the same value still advances the winning timestamp.
            # Echo the row (or its deletion) once so delta clients see it too.
            for table, pk in (claims or {}).values():
                pk_json = json.dumps(pk, sort_keys=True, separators=(",", ":"))
                touched.setdefault((table, pk_json), ("u", pk))

            change_rows: list[tuple] = []
            for (table, pk_json), (first_op, pk) in touched.items():
                cur_row = self.get(table, pk)
                if cur_row is None:
                    if first_op == "i":
                        continue  # inserted and deleted within same tx
                    change_rows.append((table, "d", pk_json, None, client_id, ts))
                else:
                    op_code = "i" if first_op == "i" else "u"
                    row_json = json.dumps(cur_row, ensure_ascii=False, separators=(",", ":"))
                    change_rows.append((table, op_code, pk_json, row_json, client_id, ts))

            if change_rows:
                c.executemany(
                    "INSERT INTO sync_change(table_name, op, pk_json, row_json, client_id, ts) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    change_rows,
                )
                last_seq = self.scalar("SELECT MAX(seq) FROM sync_change") or 0
                self._maybe_prune_sync(last_seq)

        # Update field-level LWW timestamps
        lww_keys: set[str] = set(claims or ())
        making_room = renumbered_tables(ops)
        for op in () if renumbered else ops:
            table = op["t"]
            kind = op["op"]
            if position_only(op) and table in making_room:
                continue
            if position_only(op) and table in LIST_LWW_PREFIXES:
                lww_keys.add(f"{LIST_LWW_PREFIXES[table]}:{op['pk']['id']}:position")
            elif table == "node":
                if kind == "u":
                    nid = op["pk"]["id"]
                    cols = op["old"] if (replaying and reverse) else op["new"]
                    for col in _NODE_LWW_COLS:
                        if col in cols:
                            lww_keys.add(f"node:{nid}:{col}")
                else:
                    nid = op["row"]["id"]
                    eff_kind = ("d" if kind == "i" else "i") if (replaying and reverse) else kind
                    if eff_kind == "d":
                        lww_keys.add(f"node:{nid}:purged")
                    else:
                        for col in _NODE_LWW_COLS:
                            lww_keys.add(f"node:{nid}:{col}")
            elif table == "field_value":
                d = op["pk"] if kind == "u" else op["row"]
                lww_keys.add(f"fv:{d['node_id']}:{d['field_def_id']}")
            elif table == "node_tag":
                d = op["pk"] if kind == "u" else op["row"]
                if d.get("source") == "manual":
                    lww_keys.add(f"ntag:{d['node_id']}:{d['tag']}")
            elif table == "type":
                if kind == "u":
                    tid = op["pk"]["id"]
                    cols = op["old"] if (replaying and reverse) else op["new"]
                    for col in _TYPE_LWW_COLS:
                        if col in cols:
                            lww_keys.add(f"type:{tid}:{col}")
                else:
                    tid = op["row"]["id"]
                    eff_kind = ("d" if kind == "i" else "i") if (replaying and reverse) else kind
                    if eff_kind == "d":
                        lww_keys.add(f"type:{tid}:purged")
                    else:
                        for col in _TYPE_LWW_COLS:
                            lww_keys.add(f"type:{tid}:{col}")
            elif table == "type_default_tag":
                d = op["pk"] if kind == "u" else op["row"]
                lww_keys.add(f"ttag:{d['type_id']}:{d['tag']}")
            elif table == "field_def":
                did = op["pk"]["id"] if kind == "u" else op["row"]["id"]
                lww_keys.add(f"fdef:{did}")
            elif table == "bookmark":
                bid = op["pk"]["id"] if kind == "u" else op["row"]["id"]
                lww_keys.add(f"bm:{bid}")
            elif table == "saved_search":
                sid = op["pk"]["id"] if kind == "u" else op["row"]["id"]
                lww_keys.add(f"ss:{sid}")
            elif table == "voice_readout":
                vid = op["pk"]["id"] if kind == "u" else op["row"]["id"]
                lww_keys.add(f"vr:{vid}")
            elif table == "planner_profile":
                ppid = op["pk"]["id"] if kind == "u" else op["row"]["id"]
                lww_keys.add(f"pp:{ppid}")
            elif table == "planner_context":
                cid = op["pk"]["id"] if kind == "u" else op["row"]["id"]
                lww_keys.add(f"pc:{cid}")
            elif table == "planner_state":
                pkey = op["pk"]["key"] if kind == "u" else op["row"]["key"]
                lww_keys.add(f"ps:{pkey}")
            elif table == "node_branch":
                brid = op["pk"]["id"] if kind == "u" else op["row"]["id"]
                lww_keys.add(f"br:{brid}")

        if lww_keys:
            c.executemany(
                "INSERT INTO sync_lww(entity_key, ts, writer) VALUES (?, ?, ?) "
                "ON CONFLICT(entity_key) DO UPDATE SET ts = excluded.ts, writer = excluded.writer "
                "WHERE excluded.ts > sync_lww.ts "
                "   OR (excluded.ts = sync_lww.ts AND excluded.writer >= sync_lww.writer)",
                [(k, ts, writer) for k in lww_keys],
            )

    def _maybe_prune_sync(self, last_seq: int) -> None:
        if last_seq <= MAX_SYNC_LOG or last_seq % 500 != 0:
            return
        cutoff = last_seq - MAX_SYNC_LOG
        self.conn.execute("DELETE FROM sync_change WHERE seq <= ?", (cutoff,))
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES ('sync_min_seq', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(cutoff + 1),),
        )

    def set_untracked(self, table: str, pk: dict | int, values: dict) -> None:
        """Write that is deliberately NOT undoable (e.g. fold state)."""
        if self.readonly:
            return
        _exec_update(self.conn, table, _pk(table, pk), values)

    # ---- undo log ----------------------------------------------------------

    def _record(self, label: str, ops: list[dict]) -> int:
        c = self.conn
        # a new action discards *this session's* redo branch
        c.execute("DELETE FROM undo_op WHERE group_id IN "
                  "(SELECT id FROM undo_group WHERE undone = 1 AND session = ?)", (self.session,))
        c.execute("DELETE FROM undo_group WHERE undone = 1 AND session = ?", (self.session,))
        gid = c.execute(
            "INSERT INTO undo_group(label, created_at, session) VALUES (?, ?, ?)",
            (label, utc_now(), self.session)).lastrowid
        assert gid is not None
        c.executemany(
            "INSERT INTO undo_op(group_id, seq, op) VALUES (?, ?, ?)",
            [(gid, i, json.dumps(op)) for i, op in enumerate(ops)],
        )
        self._prune()
        return gid

    def _prune(self) -> None:
        cutoff = self.scalar(
            "SELECT id FROM undo_group WHERE session = ? ORDER BY id DESC LIMIT 1 OFFSET ?",
            (self.session, self.undo_depth))
        if cutoff is not None:
            self.conn.execute("DELETE FROM undo_op WHERE group_id IN (SELECT id FROM undo_group "
                              "WHERE session = ? AND id <= ?)", (self.session, cutoff))
            self.conn.execute("DELETE FROM undo_group WHERE session = ? AND id <= ?",
                              (self.session, cutoff))

    def _check(self, op: dict, reverse: bool, *, ignore: set[str] | None = None) -> bool:
        """Before replaying op, the rows must still be as the op left them
        (for undo) or as it found them (for redo). Returns False if the op
        should be skipped (a position change for a node trashed since)."""
        ign = _NO_CONFLICT if ignore is None else ignore
        table, kind = op["t"], op["op"]
        if kind == "u":
            expect = op["new"] if reverse else op["old"]
            cur = self.get(table, op["pk"])
            ok = cur is not None and all(
                cur[k] == v for k, v in expect.items() if k not in ign)
            moved = {"parent_id", "position"} & set(expect)
            if ok and table == "node" and moved and "deleted_at" not in expect \
                    and cur["deleted_at"] is not None:
                # structural change to a node another session has since trashed
                # (trashed roots also have parent NULL, so the check above can't tell)
                if "parent_id" in moved:
                    ok = False
                else:
                    return False
            if ok and table == "node" and moved and "branch_id" not in expect \
                    and cur["branch_id"] is not None:
                ok = False
        else:
            row = op["row"]
            cur = self.get(table, _pk(table, row))
            if (kind == "i") != reverse:      # about to insert: must be absent
                ok = cur is None and self._soft_refs_exist(table, row)
            else:                             # about to delete: must be unchanged
                ok = cur is not None and all(
                    cur[k] == v for k, v in row.items() if k not in ign)
                ok = ok and not self._has_soft_dependents(table, row)
        if not ok:
            raise ConflictError("changed by another session since — cannot "
                                + ("undo" if reverse else "redo"))
        return True

    def _soft_refs_exist(self, table: str, row: dict) -> bool:
        """The things a re-inserted row refers to without a foreign key must
        still exist (e.g. a field def's owning node or type)."""
        if table == "field_def":
            owner = "node" if row["owner_kind"] == "node" else "type"
            return self.read_one(f"SELECT 1 FROM {owner} WHERE id = ?",
                                 (row["owner_id"],)) is not None
        if table == "field_value":
            d = self.read_one("SELECT kind FROM field_def WHERE id = ?", (row["field_def_id"],))
            if d is not None and d["kind"] == "node_link":
                return self.read_one("SELECT 1 FROM node WHERE id = ?",
                                     (int(row["value_text"]),)) is not None
        return True

    def _has_soft_dependents(self, table: str, row: dict) -> bool:
        """References without a foreign key (FKs are enforced by SQLite):
        field defs owned by a node/type, and link fields pointing at a node."""
        if table == "node":
            return self.read_one(
                "SELECT 1 FROM field_def WHERE owner_kind = 'node' AND owner_id = ? "
                "UNION ALL SELECT 1 FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
                "WHERE fd.kind = 'node_link' AND fv.value_text = ? LIMIT 1",
                (row["id"], str(row["id"]))) is not None
        if table == "type":
            return self.read_one("SELECT 1 FROM field_def WHERE owner_kind = 'type' "
                                 "AND owner_id = ? LIMIT 1", (row["id"],)) is not None
        if table == "field_def":
            return self.read_one("SELECT 1 FROM field_def WHERE overrides_def_id = ? LIMIT 1",
                                 (row["id"],)) is not None
        return False

    def _apply(self, op: dict, reverse: bool, *, stamp_now: str | None = None) -> None:
        table = op["t"]
        kind = op["op"]
        if kind == "u":
            values = dict(op["old"] if reverse else op["new"])
            if stamp_now is not None and table == "node" and "modified_at" in values:
                values["modified_at"] = stamp_now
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

    def _replay(self, reverse: bool, undone: int) -> str | None:
        try:
            with self._write_transaction():
                self._sync()
                self._check_remote_writable()
                g = self._last_active() if reverse else self._first_undone()
                if g is None:
                    return None
                group_id, label = g["id"], g["label"]
                ops = [json.loads(r["op"]) for r in self.read(
                    "SELECT op FROM undo_op WHERE group_id = ? ORDER BY seq", (group_id,))]
                check_ignore = (_NO_CONFLICT | {"modified_at", "created_at", "updated_at"}) if self.is_replica else None
                for op in reversed(ops) if reverse else ops:
                    if self._check(op, reverse, ignore=check_ignore):
                        self._apply(op, reverse)
                # other sessions may have added/removed siblings meanwhile: close
                # gaps/duplicates (a no-op when nobody else touched these lists)
                renumbered = self._renumber(self._affected_parents(ops))
                # row-by-row checks can't see combined effects (e.g. a redone
                # indent plus someone else's move forming a cycle): validate
                if not self._valid_after(ops):
                    raise ConflictError("changed by another session since — cannot "
                                        + ("undo" if reverse else "redo"))
                self.conn.execute("UPDATE undo_group SET undone = ? WHERE id = ?", (undone, group_id))
                if ops:
                    now = monotonic_utc_now()
                    self._record_sync(
                        ops, ts=now, writer=self.session,
                        client_id=None, replaying=True, reverse=reverse,
                    )
                    if renumbered:
                        self._record_sync(
                            renumbered, ts=now, writer=self.session, client_id=None, renumbered=True,
                        )
                    self._record_event(
                        ("Undo: " if reverse else "Redo: ") + label,
                        ops,
                        ts=now,
                    )
                    if self.is_replica and not self._suppress_outbox:
                        self._record_replay_outbox(group_id, label, ops, reverse, now)
            self.version += 1
            return label
        except sqlite3.IntegrityError:
            # e.g. undoing a creation another session has since attached data to
            raise ConflictError("changed by another session since — cannot "
                                + ("undo" if reverse else "redo")) from None

    def _record_replay_outbox(
        self, group_id: int, label: str, ops: list[dict], reverse: bool, now: str
    ) -> None:
        """Keep `sync_outbox` in sync when a replica performs local undo/redo."""
        if reverse:
            grp_rows = self.read(
                "SELECT seq, op_type, payload_json, attempted FROM sync_outbox "
                "WHERE undo_group_id = ? ORDER BY seq",
                (group_id,),
            )
            max_seq = self.scalar("SELECT MAX(seq) FROM sync_outbox")
            if grp_rows and max_seq == grp_rows[-1]["seq"] and not any(r["attempted"] for r in grp_rows):
                # This group is an unsent tail and can be put back for redo.
                saved = [
                    {"type": r["op_type"], "payload": json.loads(r["payload_json"])}
                    for r in grp_rows
                ]
                self.conn.execute(
                    "UPDATE undo_group SET sync_ops_json = ? WHERE id = ?",
                    (json.dumps(saved, ensure_ascii=False, separators=(",", ":")), group_id),
                )
                self.conn.execute("DELETE FROM sync_outbox WHERE undo_group_id = ?", (group_id,))
                return
            self.enqueue_outbox_op(
                "tx.replay",
                {"label": f"Undo: {label}", "reverse": True, "ops": ops},
                ts=now,
            )
        else:
            raw = self.scalar("SELECT sync_ops_json FROM undo_group WHERE id = ?", (group_id,))
            if raw:
                saved = json.loads(raw)
                for item in saved:
                    self.enqueue_outbox_op(
                        item["type"], item["payload"], ts=now, undo_group_id=group_id
                    )
                self.conn.execute(
                    "UPDATE undo_group SET sync_ops_json = NULL WHERE id = ?", (group_id,)
                )
                return
            self.enqueue_outbox_op(
                "tx.replay",
                {"label": f"Redo: {label}", "reverse": False, "ops": ops},
                ts=now,
            )

    def apply_remote_replay(
        self,
        label: str,
        ops: list[dict],
        *,
        reverse: bool,
        ts: str,
        writer: str,
        client_id: str | None = None,
    ) -> None:
        """Apply a `tx.replay` op received from a remote replica (undo/redo or compound).
        Raises ConflictError if the server state diverged incompatibly."""
        if self.readonly:
            raise ReadOnlyError()
        ignore = _NO_CONFLICT | {"modified_at", "created_at", "updated_at"}
        stamp = row_stamp(ts, monotonic_utc_now())
        try:
            with self._write_transaction():
                self._sync()
                self._check_remote_writable()
                for op in reversed(ops) if reverse else ops:
                    if self._check(op, reverse, ignore=ignore):
                        self._apply(op, reverse, stamp_now=stamp)
                renumbered = self._renumber(self._affected_parents(ops))
                if not self._valid_after(ops):
                    raise ConflictError("changed on server since — replay skipped")
                if ops:
                    self._record_sync(
                        ops, ts=ts, writer=writer, client_id=client_id,
                        replaying=True, reverse=reverse,
                    )
                    if renumbered:
                        self._record_sync(
                            renumbered, ts=ts, writer=writer, client_id=client_id, renumbered=True,
                        )
                    self._record_event(label, ops, ts=ts)
            if ops:
                self.version += 1
        except sqlite3.IntegrityError:
            raise ConflictError("changed on server since — replay skipped") from None

    def _affected_parents(self, ops: list[dict]) -> set[tuple[str, int | None]]:
        out: set[tuple[str, int | None]] = set()
        for op in ops:
            t = op["t"]
            if t not in _ORDERED:
                continue
            if op["op"] == "u":
                if not ({"parent_id", "position"} & (set(op["old"]) | set(op["new"]))):
                    continue
                for side in (op["old"], op["new"]):
                    if "parent_id" in side:
                        out.add((t, side["parent_id"]))
                cur = self.get(t, op["pk"])
                if cur is not None:
                    out.add((t, cur["parent_id"]))
            else:
                out.add((t, op["row"]["parent_id"]))
        return out

    def _valid_after(self, ops: list[dict]) -> bool:
        from treenode.core.typesys import effective_type_fields, own_field_defs  # no import cycle at load

        nodes: set[int] = set()
        types: set[int] = set()
        fdefs: set[int] = set()
        for op in ops:
            data = op.get("pk") or op.get("row") or {}
            if op["t"] == "node":
                nodes.add(data["id"])
            elif op["t"] == "type":
                types.add(data["id"])
            elif op["t"] in ("field_value", "node_tag"):
                nodes.add(data["node_id"])
            elif op["t"] == "field_def":
                fdefs.add(data["id"])
                row = op.get("row")
                if row is not None:
                    if row["owner_kind"] == "node":
                        nodes.add(row["owner_id"])
                    elif row["owner_kind"] == "type":
                        types.add(row["owner_id"])
        for did in fdefs:
            fd = self.read_one(
                "SELECT owner_kind, owner_id, overrides_def_id FROM field_def WHERE id = ?", (did,)
            )
            if fd is None:
                continue
            if fd["owner_kind"] == "node":
                if self.read_one("SELECT 1 FROM node WHERE id = ?", (fd["owner_id"],)) is None:
                    return False
                nodes.add(fd["owner_id"])
            elif fd["owner_kind"] == "type":
                if self.read_one("SELECT 1 FROM type WHERE id = ?", (fd["owner_id"],)) is None:
                    return False
                types.add(fd["owner_id"])
            if fd["overrides_def_id"] is not None:
                if self.read_one("SELECT 1 FROM field_def WHERE id = ?", (fd["overrides_def_id"],)) is None:
                    return False
            for r in self.read("SELECT node_id FROM field_value WHERE field_def_id = ?", (did,)):
                nodes.add(r["node_id"])
        for table, ids in (("node", nodes), ("type", types)):
            for i in ids:
                row = self.read_one(f"SELECT * FROM {_q(table)} WHERE id = ?", (i,))
                if row is None:
                    continue
                if table == "node":
                    if row["deleted_at"] is not None and row["parent_id"] is not None:
                        return False
                    if row["branch_id"] is not None and row["deleted_at"] is not None:
                        return False
                    if row["parent_id"] is not None:
                        p_br = self.scalar("SELECT branch_id FROM node WHERE id = ?", (row["parent_id"],))
                        if p_br != row["branch_id"]:
                            return False
                seen = {i}
                p = row["parent_id"]
                while p is not None:
                    if p in seen:
                        return False  # parent cycle
                    seen.add(p)
                    p = self.scalar(f"SELECT parent_id FROM {_q(table)} WHERE id = ?", (p,))
        # nodes whose inherited fields may have changed with a touched type
        eff_defs: dict[int, list] = {}
        if types:
            sub = set(types)
            frontier = list(types)
            while frontier:
                frontier = [r["id"] for r in self.read(
                    f"SELECT id FROM type WHERE parent_id IN ({','.join('?' * len(frontier))})",
                    frontier) if r["id"] not in sub]
                sub.update(frontier)
            for tid in sub:
                if self.read_one("SELECT 1 FROM type WHERE id = ?", (tid,)) is None:
                    continue
                eff = effective_type_fields(self, tid)
                eff_defs[tid] = eff
                if len({d.name.casefold() for d in eff}) != len(eff):
                    return False
            nodes |= {r["id"] for r in self.read(
                f"SELECT id FROM node WHERE type_id IN ({','.join('?' * len(sub))})", list(sub))}
        cache: dict[int, set[int]] = {}
        for nid in nodes:
            row = self.read_one("SELECT type_id FROM node WHERE id = ?", (nid,))
            if row is None:
                continue
            tid = row["type_id"]
            if tid not in eff_defs:
                eff_defs[tid] = effective_type_fields(self, tid)
            if tid not in cache:
                cache[tid] = {d.id for d in eff_defs[tid]}
            own = own_field_defs(self, "node", nid)
            names = [d.name.casefold() for d in eff_defs[tid]] + [d.name.casefold() for d in own]
            if len(set(names)) != len(names):
                return False
            for v in self.read(
                "SELECT fd.id, fd.kind, fd.owner_kind, fd.owner_id, fv.value_text "
                "FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
                "WHERE fv.node_id = ?", (nid,)
            ):
                if v["owner_kind"] == "node":
                    if v["owner_id"] != nid:
                        return False
                elif v["id"] not in cache[tid]:
                    return False
                if v["kind"] == "node_link":
                    try:
                        target_id = int(v["value_text"])
                    except ValueError:
                        return False
                    if self.read_one("SELECT 1 FROM node WHERE id = ?", (target_id,)) is None:
                        return False
        return True

    def _renumber(self, parents: set[tuple[str, int | None]]) -> list[dict]:
        """Make live sibling positions 0..n-1, keeping their order. Returns
        update ops for any rows whose position changed (for sync_change)."""
        changed: list[dict] = []
        for table, parent in parents:
            extra = " AND deleted_at IS NULL AND branch_id IS NULL" if table == "node" else ""
            kids = self.read(f"SELECT id, position FROM {_q(table)} WHERE parent_id IS ? "
                             f"AND position >= 0{extra} ORDER BY position, id", (parent,))
            for i, k in enumerate(kids):
                if k["position"] != i:
                    _exec_update(self.conn, table, {"id": k["id"]}, {"position": i})
                    self._index_event(table, "u", {"id": k["id"], "position": i})
                    changed.append({
                        "t": table, "op": "u", "pk": {"id": k["id"]},
                        "old": {"position": k["position"]}, "new": {"position": i},
                    })
        return changed

    def _last_active(self) -> dict | None:
        return self.read_one("SELECT id, label FROM undo_group WHERE undone = 0 AND session = ? "
                             "ORDER BY id DESC LIMIT 1", (self.session,))

    def _first_undone(self) -> dict | None:
        return self.read_one("SELECT id, label FROM undo_group WHERE undone = 1 AND session = ? "
                             "ORDER BY id ASC LIMIT 1", (self.session,))

    def undo(self) -> str | None:
        """Undo this session's most recent action. Returns its label, or None.
        Raises ConflictError if another session has changed those rows since."""
        if self.readonly:
            raise ReadOnlyError()
        return self._replay(reverse=True, undone=1)

    def redo(self) -> str | None:
        if self.readonly:
            raise ReadOnlyError()
        return self._replay(reverse=False, undone=0)

    def undo_to(self, group_id: int) -> int:
        """Undo/redo this session's history so that group_id is the last
        applied action. Returns the number of steps taken."""
        if self.readonly:
            raise ReadOnlyError()
        self.sync()
        steps = 0
        g = self.read_one("SELECT id, undone FROM undo_group WHERE id = ? AND session = ?",
                          (group_id, self.session))
        if g is None:
            return 0
        if g["undone"]:
            while (nxt := self._first_undone()) and nxt["id"] <= group_id:
                self.redo()
                steps += 1
        else:
            while (last := self._last_active()) and last["id"] > group_id:
                self.undo()
                steps += 1
        return steps

    def can_undo(self) -> bool:
        return self._last_active() is not None

    def can_redo(self) -> bool:
        return self._first_undone() is not None

    def undo_history(self) -> list[dict]:
        """This session's groups, oldest first: {id, label, created_at, undone}."""
        return self.read("SELECT id, label, created_at, undone FROM undo_group "
                         "WHERE session = ? ORDER BY id", (self.session,))

    def clear_undo(self) -> None:
        """Forget this session's undo history."""
        if self.readonly:
            raise ReadOnlyError()
        with self._write_transaction():
            self.conn.execute("DELETE FROM undo_op WHERE group_id IN "
                              "(SELECT id FROM undo_group WHERE session = ?)", (self.session,))
            self.conn.execute("DELETE FROM undo_group WHERE session = ?", (self.session,))
        self.version += 1

    # ---- append-only cross-session event log -------------------------------

    def _record_event(self, label: str, ops: list[dict], *,
                      ts: str | None = None, source: str | None = None) -> None:
        """Append a compact summary row to `event_log` (must run inside an active write tx)."""
        node_names: dict[int, str] = {}
        affected: list[int] = []
        seen: set[int] = set()
        pos_only_nodes: list[int] = []

        def add(nid: int) -> None:
            if nid not in seen:
                seen.add(nid)
                affected.append(nid)

        for op in ops:
            t, kind = op["t"], op["op"]
            if t == "node":
                if kind in ("i", "d"):
                    row = op["row"]
                    nid = row["id"]
                    node_names[nid] = row["name"]
                    add(nid)
                else:
                    nid = op["pk"]["id"]
                    if "name" in op["new"]:
                        node_names[nid] = op["new"]["name"]
                    if set(op["new"]) - {"position"}:
                        add(nid)
                    else:
                        pos_only_nodes.append(nid)
            elif t in ("node_tag", "field_value", "bookmark", "node_branch", "node_snapshot"):
                data = op.get("pk") or op.get("row") or {}
                nid = data.get("node_id")
                if isinstance(nid, int):
                    add(nid)
            elif t == "field_def":
                row = op.get("row") or self.get("field_def", op["pk"])
                if row is not None and row.get("owner_kind") == "node":
                    add(row["owner_id"])

        if not affected and pos_only_nodes:
            # Pure reorder (e.g. sort_children): attribute to the shared parent node if any
            parents: set[int | None] = set()
            for nid in pos_only_nodes:
                r = self.get("node", nid)
                if r is not None:
                    parents.add(r["parent_id"])
            if len(parents) == 1:
                only = next(iter(parents))
                if only is not None:
                    add(only)

        summary: list[dict[str, Any]] = []
        for nid in affected[:MAX_EVENT_NODES]:
            r = self.get("node", nid)
            name = r["name"] if r is not None else node_names.get(nid, f"#{nid}")
            summary.append({"id": nid, "name": name})

        self._insert_event_row(label, summary, affected, ts=ts, source=source)

    def _insert_event_row(self, label: str, summary: list[dict[str, Any]],
                          node_ids: list[int], *, ts: str | None = None,
                          source: str | None = None) -> None:
        now = ts or utc_now()
        src = source or self.session
        nodes_json = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
        cur = self.conn.execute(
            "INSERT INTO event_log(created_at, source, label, nodes_json, node_count) "
            "VALUES (?, ?, ?, ?, ?)",
            (now, src, label, nodes_json, len(node_ids)),
        )
        eid = cur.lastrowid
        if eid is not None and node_ids:
            self.conn.executemany(
                "INSERT OR IGNORE INTO event_log_node(event_id, node_id) VALUES (?, ?)",
                [(eid, nid) for nid in node_ids],
            )

    def record_event(self, label: str, node_ids: Iterable[int] = (), *,
                     ts: str | None = None, source: str | None = None) -> None:
        """Record an event for non-action mutations (e.g. whole-DB snapshot create/delete)."""
        ids = list(dict.fromkeys(node_ids))
        summary = []
        for nid in ids[:MAX_EVENT_NODES]:
            r = self.get("node", nid)
            summary.append({"id": nid, "name": r["name"] if r is not None else f"#{nid}"})
        self._insert_event_row(label, summary, ids, ts=ts, source=source)

    def event_log(
        self,
        *,
        node_id: int | None = None,
        source: str | None = None,
        query: str | None = None,
        before_id: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Query the append-only cross-session event log (newest first)."""
        joins = ""
        where: list[str] = []
        params: list[Any] = []
        if node_id is not None:
            joins = " JOIN event_log_node eln ON eln.event_id = e.id"
            where.append("eln.node_id = ?")
            params.append(node_id)
        if source and source != "all":
            if source == "web":
                where.append("(e.source = 'web' OR e.source LIKE 'web:%')")
            elif source == "tui":
                where.append("e.source = 'tui'")
            else:
                where.append("e.source = ?")
                params.append(source)
        if query and query.strip():
            q = f"%{query.strip().lower()}%"
            where.append("(LOWER(e.label) LIKE ? OR LOWER(e.nodes_json) LIKE ?)")
            params.extend([q, q])
        if before_id is not None:
            where.append("e.id < ?")
            params.append(before_id)
        sql = (
            "SELECT e.id, e.created_at, e.source, e.label, e.nodes_json, e.node_count "
            f"FROM event_log e{joins}"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY e.id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = self.read(sql, params)
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                nodes = json.loads(r["nodes_json"])
            except ValueError:
                nodes = []
            out.append({
                "id": r["id"],
                "created_at": r["created_at"],
                "source": r["source"],
                "label": r["label"],
                "nodes": nodes,
                "node_count": r["node_count"],
            })
        return out


def import_inventory(tx: Tx, start: int = 0) -> tuple[dict[str, list[int]], str]:
    """Pair new IDs in insertion order. Detect divergent trees even at equal counts."""
    ids: dict[str, list[int]] = {}
    ordinal: dict[tuple[str, int], int] = {}
    digest = hashlib.sha256()
    for op in tx.ops[start:]:
        if op["op"] != "i" or "id" not in op["row"]:
            continue
        kind, row = op["t"], op["row"]
        entries = ids.setdefault(kind, [])
        ordinal[kind, row["id"]] = len(entries)
        entries.append(row["id"])
        # Local and server IDs differ. Encode references within the batch
        # by insertion order instead, including the owner of each field_def.
        parent = ordinal.get((kind, row.get("parent_id")))
        owner = ordinal.get((row.get("owner_kind"), row.get("owner_id")))
        shape = (kind, row.get("name"), row.get("kind"), parent, owner)
        digest.update(json.dumps(shape, ensure_ascii=False).encode("utf-8"))
    return ids, digest.hexdigest()
