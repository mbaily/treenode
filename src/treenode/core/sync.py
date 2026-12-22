"""Local-first sync protocol, field-level LWW conflict resolution, and ID remapping.

Pure core module (never imports `ui` or `web`). Every mutation applied during a
sync push flows through `Store.action()` and `treenode.core.{ops,versioning,tagops}`
so SQLite remains the single source of truth, undo logs stay consistent, and
live TUI sessions see edits via `PRAGMA data_version`.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from treenode.core import fields as F
from treenode.core import ops
from treenode.core import tagops
from treenode.core import typesys as T
from treenode.core import versioning as V
from treenode.core.fields import Kind
from treenode.core.query import resolve_node_ref, run_query, strip_query_prefix
from treenode.core.store import (
    LIST_LWW_PREFIXES,
    MAX_CLIENT_CLOCK_AHEAD,
    ConflictError,
    Store,
    import_inventory,
    position_only,
)
from treenode.core.tags import normalize_tag
from treenode.db.schema import ROOT_TYPE_ID, SCHEMA_VERSION, monotonic_utc_now, utc_now
from treenode.errors import (
    NameConflictError,
    NotFoundError,
    ReadOnlyError,
    TreenodeError,
    ValidationError,
)

SYNC_TABLES: tuple[str, ...] = (
    "type",
    "type_default_tag",
    "node",
    "node_tag",
    "field_def",
    "field_value",
    "bookmark",
    "saved_search",
    "voice_readout",
    "planner_profile",
    "planner_context",
    "planner_state",
    "node_branch",
    "node_snapshot",
    "db_snapshot",
)

# Raised by a malformed payload (missing ID, wrong type, bad number).
_MALFORMED_OP_ERRORS: tuple[type[Exception], ...] = (
    AssertionError, AttributeError, KeyError, TypeError, ValueError, OverflowError, sqlite3.IntegrityError,
    # A value SQLite cannot store (list, object), or a query or regex nested too deeply.
    sqlite3.ProgrammingError, sqlite3.InterfaceError, sqlite3.DataError, RecursionError,
)


def _is_op_error(e: Exception) -> bool:
    """Is this the op's own fault? A full disk or a locked database is not:
    a retry can succeed, so those must fail the request and keep the queue."""
    if isinstance(e, sqlite3.OperationalError):
        # e.g. an unknown column in a tx.replay row from a newer client
        return getattr(e, "sqlite_errorcode", None) == sqlite3.SQLITE_ERROR
    return isinstance(e, (TreenodeError, *_MALFORMED_OP_ERRORS))


# How far ahead of the server an op's timestamp may be and still be used as
# its LWW stamp (rows already fall back to the server clock: `row_stamp`).
# Tests replay fixed future timestamps and switch this off (conftest.py).
LWW_CLOCK_AHEAD: Any = MAX_CLIENT_CLOCK_AHEAD

_TEMP_WIKILINK_RE = re.compile(r"\[\[([ \t]*)#(-\d+)(?=[ \t]*(?:\\?\||\]|#))")


def normalize_ts(ts: str | None) -> str:
    """Normalize any ISO-8601 UTC timestamp to fixed 27-char microsecond UTC form
    (`YYYY-MM-DDTHH:MM:SS.ffffffZ`) so lexicographical comparison is exact."""
    if not ts:
        return utc_now()
    try:
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        else:
            dt = dt.astimezone(UTC)
        return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")
    except ValueError:
        return utc_now()


def lww_wins(store: Store, entity_key: str, ts: str, writer: str) -> bool:
    """Field-level Last-Write-Wins comparison with deterministic tie-breaking.

    Returns True if `(ts, writer)` wins over the current stored timestamp for
    `entity_key` (or if none is stored yet). Same writer at same timestamp wins
    so sequential ops from one client within the same microsecond apply."""
    row = store.read_one("SELECT ts, writer FROM sync_lww WHERE entity_key = ?", (entity_key,))
    if row is None:
        return True
    cur_ts, cur_writer = row["ts"], row["writer"]
    if ts != cur_ts:
        return ts > cur_ts
    if writer == cur_writer:
        return True
    return writer > cur_writer


def get_full_snapshot(store: Store, *, default_currency: str = ops.DEFAULT_CURRENCY) -> dict[str, Any]:
    """Return a complete JSON-serializable snapshot of the database + LWW metadata."""
    with store.read_snapshot(sync=True):
        tables = {t: store.read(f'SELECT * FROM "{t}"') for t in SYNC_TABLES}
        lww = {
            r["entity_key"]: [r["ts"], r["writer"]]
            for r in store.read("SELECT entity_key, ts, writer FROM sync_lww")
        }
        seq = store.sync_seq()
        min_seq_raw = store.scalar("SELECT value FROM meta WHERE key = 'sync_min_seq'")
        min_seq = int(min_seq_raw) if min_seq_raw is not None else 1
        return {
            "full": True,
            "file_uuid": store.file_uuid(),
            "schema_version": SCHEMA_VERSION,
            "readonly": store.readonly,
            "default_currency": default_currency,
            "now": utc_now(),
            "seq": seq,
            "min_seq": min_seq,
            "tables": tables,
            "lww": lww,
            "undo_history": store.undo_history(),
        }


def get_changes_since(
    store: Store,
    since: int,
    *,
    file_uuid: str | None = None,
    default_currency: str = ops.DEFAULT_CURRENCY,
) -> dict[str, Any]:
    """Return incremental changes since `since`, or a full snapshot if needed."""
    with store.read_snapshot(sync=True):
        return _get_changes_since_in_snapshot(
            store, since, file_uuid=file_uuid, default_currency=default_currency
        )


def _get_changes_since_in_snapshot(
    store: Store,
    since: int,
    *,
    file_uuid: str | None = None,
    default_currency: str = ops.DEFAULT_CURRENCY,
) -> dict[str, Any]:
    cur_uuid = store.file_uuid()
    if file_uuid and file_uuid != cur_uuid:
        return get_full_snapshot(store, default_currency=default_currency)

    seq = store.sync_seq()
    min_seq_raw = store.scalar("SELECT value FROM meta WHERE key = 'sync_min_seq'")
    min_seq = int(min_seq_raw) if min_seq_raw is not None else 1

    # A cursor can be ahead after restoring a backup with the same UUID.
    # Zero is also a real cursor (a replica cloned when the DB was empty).
    if since < min_seq - 1 or since > seq:
        return get_full_snapshot(store, default_currency=default_currency)

    if since == seq:
        return {
            "full": False,
            "file_uuid": cur_uuid,
            "readonly": store.readonly,
            "default_currency": default_currency,
            "now": utc_now(),
            "seq": seq,
            "changes": [],
            "lww": {},
            "undo_history": store.undo_history(),
        }

    rows = store.read(
        "SELECT seq, table_name, op, pk_json, row_json, client_id, ts "
        "FROM sync_change WHERE seq > ? ORDER BY seq",
        (since,),
    )
    # No filtering or paging: every retained sequence must be represented.
    if len(rows) != seq - since or any(r["table_name"] == "__full__" for r in rows):
        return get_full_snapshot(store, default_currency=default_currency)

    changes: list[dict[str, Any]] = []
    lww_prefixes: set[str] = set()
    for r in rows:
        pk = json.loads(r["pk_json"])
        row = json.loads(r["row_json"]) if r["row_json"] is not None else None
        t = r["table_name"]
        changes.append({
            "seq": r["seq"],
            "table": t,
            "op": r["op"],
            "pk": pk,
            "row": row,
            "client_id": r["client_id"],
            "ts": r["ts"],
        })
        if t == "node" and "id" in pk:
            lww_prefixes.add(f"node:{pk['id']}:")
        elif t == "field_value" and "node_id" in pk and "field_def_id" in pk:
            lww_prefixes.add(f"fv:{pk['node_id']}:{pk['field_def_id']}")
        elif t == "node_tag" and pk.get("source") == "manual":
            lww_prefixes.add(f"ntag:{pk['node_id']}:{pk['tag']}")
        elif t == "type" and "id" in pk:
            lww_prefixes.add(f"type:{pk['id']}:")
        elif t == "type_default_tag" and "type_id" in pk:
            lww_prefixes.add(f"ttag:{pk['type_id']}:{pk['tag']}")
        elif t == "field_def" and "id" in pk:
            lww_prefixes.add(f"fdef:{pk['id']}")
        elif t == "bookmark" and "id" in pk:
            lww_prefixes.update((f"bm:{pk['id']}", f"bm:{pk['id']}:position"))
        elif t == "saved_search" and "id" in pk:
            lww_prefixes.update((f"ss:{pk['id']}", f"ss:{pk['id']}:position"))
        elif t == "voice_readout" and "id" in pk:
            lww_prefixes.update((f"vr:{pk['id']}", f"vr:{pk['id']}:position"))
        elif t == "planner_profile" and "id" in pk:
            lww_prefixes.add(f"pp:{pk['id']}")
        elif t == "planner_context" and "id" in pk:
            lww_prefixes.update((f"pc:{pk['id']}", f"pc:{pk['id']}:position"))
        elif t == "node_branch" and "id" in pk:
            lww_prefixes.add(f"br:{pk['id']}")
        elif t == "planner_state" and "key" in pk:
            lww_prefixes.add(f"ps:{pk['key']}")

    lww: dict[str, list[str]] = {}
    if lww_prefixes:
        exact_keys = [k for k in lww_prefixes if not k.endswith(":")]
        prefix_keys = [k for k in lww_prefixes if k.endswith(":")]
        if exact_keys:
            placeholders = ",".join("?" * len(exact_keys))
            for lr in store.read(
                f"SELECT entity_key, ts, writer FROM sync_lww WHERE entity_key IN ({placeholders})",
                exact_keys,
            ):
                lww[lr["entity_key"]] = [lr["ts"], lr["writer"]]
        for pfx in prefix_keys:
            for lr in store.read(
                "SELECT entity_key, ts, writer FROM sync_lww "
                "WHERE entity_key >= ? AND entity_key < ?",
                (pfx, pfx[:-1] + ";"),  # ';' is ASCII 59, ':' is ASCII 58
            ):
                lww[lr["entity_key"]] = [lr["ts"], lr["writer"]]

    return {
        "full": False,
        "file_uuid": cur_uuid,
        "readonly": store.readonly,
        "default_currency": default_currency,
        "now": utc_now(),
        "seq": seq,
        "changes": changes,
        "lww": lww,
        "undo_history": store.undo_history(),
    }


def remap_wikilinks_text(text: str, node_map: dict[str, int]) -> str:
    """Replace `[[#-123...]]` temp ID references in Markdown notes/text using `node_map`."""
    if not text or not node_map or "[[" not in text or "#-" not in text:
        return text

    def _sub(m: re.Match[str]) -> str:
        ws, tid = m.group(1), m.group(2)
        mapped = node_map.get(tid)
        return f"[[{ws}#{mapped}" if mapped is not None else m.group(0)

    return _TEMP_WIKILINK_RE.sub(_sub, text)


def remap_snapshot_payload(
    payload_json: str,
    node_map: dict[str, int] | None,
    type_map: dict[str, int] | None,
) -> str:
    """Remap temporary node/type IDs and wikilinks inside a `node_snapshot.payload` JSON string."""
    if not payload_json or (not node_map and not type_map):
        return payload_json
    try:
        root = json.loads(payload_json)
    except (TypeError, ValueError):
        return payload_json
    if not isinstance(root, dict):
        return payload_json
    nmap = node_map or {}
    tmap = type_map or {}
    changed = False

    def _walk(node: dict[str, Any]) -> None:
        nonlocal changed
        oid = node.get("orig_id")
        if oid is not None and str(oid) in nmap:
            node["orig_id"] = nmap[str(oid)]
            changed = True
        tid = node.get("type_id")
        if tid is not None and str(tid) in tmap:
            node["type_id"] = tmap[str(tid)]
            changed = True
        notes = node.get("notes")
        if isinstance(notes, str) and nmap:
            new_notes = remap_wikilinks_text(notes, nmap)
            if new_notes != notes:
                node["notes"] = new_notes
                changed = True
        for d in node.get("adhoc_defs") or ():
            if isinstance(d, dict) and isinstance(d.get("options"), dict):
                dv = d["options"].get("default_value")
                if isinstance(dv, str) and nmap:
                    new_dv = remap_field_default(d.get("kind"), dv, nmap)
                    if new_dv != dv:
                        d["options"]["default_value"] = new_dv
                        changed = True
        for v in node.get("values") or ():
            if isinstance(v, dict) and isinstance(v.get("value_text"), str) and nmap:
                kind = v.get("kind")
                vt = v["value_text"]
                if kind == "node_link" and vt in nmap:
                    mapped = nmap[vt]
                    v["value_text"] = str(mapped)
                    v["value_num"] = mapped
                    changed = True
                elif kind == "text":
                    new_vt = remap_wikilinks_text(vt, nmap)
                    if new_vt != vt:
                        v["value_text"] = new_vt
                        changed = True
        for c in node.get("children") or ():
            if isinstance(c, dict):
                _walk(c)

    _walk(root)
    if not changed:
        return payload_json
    return json.dumps(root, ensure_ascii=False, separators=(",", ":"))


class _IdMapper:
    """Per-client persistent mapping from temporary offline IDs to server IDs."""

    def __init__(self, store: Store, client_id: str):
        self.store = store
        self.client_id = client_id
        self.maps: dict[str, dict[str, int]] = {}
        for r in store.read(
            "SELECT entity_kind, client_uid, server_id FROM sync_id_map WHERE client_id = ?",
            (client_id,),
        ):
            # Older upserts recorded permanent IDs, sometimes redirecting
            # later edits to another row after a concurrent rename.
            if _is_temp_id(r["client_uid"]):
                self.maps.setdefault(r["entity_kind"], {})[r["client_uid"]] = r["server_id"]

    def resolve(self, kind: str, val: Any) -> int | None:
        if val is None or val == "":
            return None
        s = str(val)
        m = self.maps.get(kind)
        if m and s in m:
            return m[s]
        try:
            n = int(val)
        except (TypeError, ValueError) as e:
            raise ValidationError(f"invalid {kind} id: {val!r}") from e
        if n < 0:
            raise NotFoundError(f"unmapped temporary {kind} id: {n}")
        return n

    def resolve_list(self, kind: str, vals: list[Any]) -> list[int]:
        out: list[int] = []
        for v in vals:
            rid = self.resolve(kind, v)
            if rid is not None:
                out.append(rid)
        return out

    def record(self, kind: str, temp_id: Any, server_id: int) -> None:
        if temp_id is None:
            return
        uid = str(temp_id)
        # int(-1.5) is negative, but both clients reject the entire push
        # receipt if an ID map contains a non-integer key such as "-1.5".
        if not re.fullmatch(r"-[0-9]+", uid):
            raise ValidationError(f"invalid temporary {kind} id")
        self.maps.setdefault(kind, {})[uid] = server_id
        self.store.conn.execute(
            "INSERT INTO sync_id_map(client_id, entity_kind, client_uid, server_id) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(client_id, entity_kind, client_uid) DO UPDATE SET server_id = excluded.server_id",
            (self.client_id, kind, uid, server_id),
        )

    def node_map(self) -> dict[str, int]:
        return self.maps.get("node", {})


def _save_client_op(store: Store, client_id: str, op_id: str, result: dict[str, Any]) -> None:
    store.conn.execute(
        "INSERT OR IGNORE INTO sync_client_op(client_id, op_id, applied_at, result_json) "
        "VALUES (?, ?, ?, ?)",
        (client_id, op_id, utc_now(), json.dumps(result, ensure_ascii=False, separators=(",", ":"))),
    )


def remap_field_default(
    kind: str | None, value: str, node_map: dict[str, int], *, require_mapped: bool = False,
) -> str:
    """Defaults use storage text, including numeric node links. Leave literal strings alone."""
    if kind == "text":
        return remap_wikilinks_text(value, node_map)
    if kind == "node_link":
        # Older sparse undo patches can contain a literal from before a
        # kind change. Only the server has authority to reject new input.
        try:
            target = F.parse(Kind.NODE_LINK, value)
        except ValidationError:
            if require_mapped:
                raise
            return value
        if target < 0:
            if str(target) in node_map:
                return str(node_map[str(target)])
            if require_mapped:
                raise NotFoundError(f"unmapped temporary node id: {target}")
    return value


def _extract_field_opts(p: dict[str, Any], mapper: _IdMapper, kind: str) -> dict[str, Any]:
    opts = {k: p[k] for k in F.OPTION_KEYS if k in p}
    if isinstance(opts.get("default_value"), str):
        opts["default_value"] = remap_field_default(
            kind, opts["default_value"], mapper.node_map(), require_mapped=True,
        )
    return opts


def apply_sync_ops(
    store: Store,
    client_id: str,
    ops_list: list[dict[str, Any]],
    *,
    default_currency: str = ops.DEFAULT_CURRENCY,
    base_seq: int | None = None,
) -> dict[str, Any]:
    """Apply a batch of client operations idempotently with field-level LWW and ID remapping.

    base_seq: the client's sync position (what it had pulled) when it made these
    ops. The response's `stale_base` is true if any other writer changed the
    database after it, so the client's optimistic results may differ from the
    server's and it should pull full state rather than a delta."""
    if store.readonly:
        raise ReadOnlyError()
    if not client_id or not isinstance(client_id, str):
        raise ValidationError("client_id is required")
    if not isinstance(ops_list, list):
        raise ValidationError("ops must be a list")

    store.sync()
    # Capture seq before applying the batch: after a backup restore or a
    # concurrent push from another tab sharing client_id, the batch itself
    # may advance the server past the client's previous cursor.
    pre_seq = store.sync_seq()
    rewound = base_seq is not None and base_seq > pre_seq
    mapper: _IdMapper | None = None
    results: list[dict[str, Any]] = []
    prev_ts: str | None = None
    prev_suppress = store._suppress_outbox
    store._suppress_outbox = True
    try:
        for raw_op in ops_list:
            if not isinstance(raw_op, dict):
                results.append({"op_id": None, "status": "error", "error": "op must be an object"})
                continue
            op_id = str(raw_op.get("op_id") or "")
            op_type = str(raw_op.get("type") or "")
            payload = raw_op.get("payload") if isinstance(raw_op.get("payload"), dict) else {}

            if not op_id or not op_type:
                results.append({"op_id": op_id or None, "status": "error", "error": "op_id and type required"})
                continue

            # Serialize the lookup with the mutation. A crash before the
            # receipt is saved must not leave an edit that a retry repeats.
            with store._write_transaction():
                if store.sync() or mapper is None:
                    mapper = _IdMapper(store, client_id)
                prev = store.read_one(
                    "SELECT result_json FROM sync_client_op WHERE client_id = ? AND op_id = ?",
                    (client_id, op_id),
                )
                if prev is not None:
                    cached = json.loads(prev["result_json"])
                    cached["duplicate"] = True
                    results.append(cached)
                    continue

                try:
                    # Even timestamp conversion can fail (wrong JSON type or
                    # UTC offset outside the datetime range). Cache its receipt too.
                    ts = normalize_ts(raw_op.get("ts"))
                    if LWW_CLOCK_AHEAD is not None:
                        ts = _clamp_ts(ts, LWW_CLOCK_AHEAD)
                    # A queue is in the order the user worked. If the device's
                    # clock was set back meanwhile, a later edit must still
                    # replace this client's own earlier one.
                    if prev_ts is not None and ts < prev_ts:
                        ts = _just_after(prev_ts)
                    prev_ts = ts
                    # Some operations (undo_to, snapshot restore) span several
                    # actions. Roll all of them back before recording an error.
                    with store._write_transaction():
                        res = _apply_one(store, mapper, client_id, op_id, op_type, ts, payload, default_currency)
                except (TreenodeError, sqlite3.OperationalError, *_MALFORMED_OP_ERRORS) as e:
                    if not _is_op_error(e):
                        raise
                    # SQLite can immediately reuse rolled-back rowids. Discard
                    # any in-memory temporary mappings from this failed op.
                    # A malformed payload is that op's error, never a failed
                    # request: a 500 would keep the whole queue from draining.
                    mapper = None
                    msg = str(e) if isinstance(e, TreenodeError) else f"malformed {op_type} op: {type(e).__name__}"
                    res = {"op_id": op_id, "status": "error", "error": msg}
                _save_client_op(store, client_id, op_id, res)

            results.append(res)
    finally:
        store._suppress_outbox = prev_suppress

    # Only return mappings from committed results, including replayed ops.
    id_map: dict[str, dict[str, int]] = {}
    for result in results:
        for kind, mapping in result.get("created", {}).items():
            for uid, sid in mapping.items():
                if _is_temp_id(uid):
                    id_map.setdefault(kind, {})[uid] = sid

    # A lost first response can hide a rewind on the retry, and a second tab
    # sharing client_id can advance the server before our batch starts.
    stale_base = base_seq is not None and (
        rewound or pre_seq > base_seq or any(r.get("duplicate") for r in results)
        or store.scalar(
            "SELECT 1 FROM sync_change WHERE seq > ? AND client_id IS NOT ? LIMIT 1",
            (base_seq, client_id),
        ) is not None
    )
    return {
        "ok": True,
        "seq": store.sync_seq(),
        "stale_base": stale_base,
        "id_map": id_map,
        "results": results,
        "undo_history": store.undo_history(),
    }


def _lww_newer(store: Store, keys: list[str], ts: str, writer: str) -> bool:
    """Does any of these LWW keys carry a write newer than (ts, writer)?"""
    return any(not lww_wins(store, k, ts, writer) for k in keys)


def _field_has_newer_values(store: Store, did: int, ts: str, writer: str) -> bool:
    """Check a whole type field without fetching every value into Python."""
    return store.scalar(
        "SELECT 1 FROM field_value v JOIN sync_lww l "
        "ON l.entity_key = 'fv:' || v.node_id || ':' || v.field_def_id "
        "WHERE v.field_def_id = ? AND (l.ts > ? OR (l.ts = ? AND l.writer > ?)) LIMIT 1",
        (did, ts, ts, writer),
    ) is not None


def _lww_newer_prefixes(store: Store, prefixes: list[str], ts: str, writer: str) -> bool:
    """Like `_lww_newer` for every key under each prefix (ending in ':')."""
    for pfx in prefixes:
        if store.scalar(
            "SELECT 1 FROM sync_lww WHERE entity_key >= ? AND entity_key < ? "
            "AND (ts > ? OR (ts = ? AND writer > ?)) LIMIT 1",
            (pfx, pfx[:-1] + ";", ts, ts, writer),
        ) is not None:
            return True
    return False


def _clamp_ts(ts: str, ahead: Any) -> str:
    """`ts` (normalized), or the server's clock if `ts` is more than `ahead` in its future."""
    now = monotonic_utc_now()
    limit = (datetime.fromisoformat(now[:-1] + "+00:00") + ahead).isoformat(timespec="microseconds")
    return now if ts > limit.replace("+00:00", "Z") else ts


def _just_after(ts: str) -> str:
    dt = datetime.fromisoformat(ts) + timedelta(microseconds=1)
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _is_temp_id(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    try:
        return int(val) < 0
    except (TypeError, ValueError):
        return False


def replay_target(op: dict[str, Any]) -> tuple[str, str]:
    """Direct target of an undo patch, distinct from references to it."""
    row = op["pk"] if op["op"] == "u" else op["row"]
    if op["t"] == "type_default_tag":
        return "type", str(row["type_id"])
    return op["t"], str(row.get("id"))


def _apply_one(
    store: Store,
    mapper: _IdMapper,
    client_id: str,
    op_id: str,
    op_type: str,
    ts: str,
    p: dict[str, Any],
    default_currency: str,
) -> dict[str, Any]:
    """Execute one sync op inside `Store.action()` with LWW checks."""
    writer = client_id
    created: dict[str, dict[str, int]] = {}
    notes_warn: list[str] = []

    def _rec(kind: str, temp_id: Any, server_id: int) -> None:
        if _is_temp_id(temp_id):
            mapper.record(kind, temp_id, server_id)
            created.setdefault(kind, {})[str(temp_id)] = server_id

    def _res(status: str = "applied", **extra: Any) -> dict[str, Any]:
        out: dict[str, Any] = {"op_id": op_id, "status": status}
        if created:
            out["created"] = created
        if notes_warn:
            out["warnings"] = notes_warn
        out.update(extra)
        return out

    def _action(label: str):
        return store.action(label, lww_ts=ts, lww_writer=writer, client_id=client_id)

    def _anchor_position(parent: int | None, fallback: int | None, exclude: tuple[int, ...] = ()) -> int | None:
        """Index among parent's children before the client's `before_id`.

        The client's index only fits its own sibling list. Fall back to it if
        the anchor is no longer a sibling there; None anchor means the end.
        """
        if "before_id" not in p:
            return fallback
        try:
            before = mapper.resolve("node", p.get("before_id"))
        except NotFoundError:
            return fallback
        if before is None:
            return None
        kids = store.index.children(parent)
        return kids.index(before) if before in kids and before not in exclude else fallback

    def _branches_win(node_id: int) -> bool:
        # Switching or promoting changes which of a node's branches is active.
        return all(
            lww_wins(store, f"br:{r['id']}", ts, writer)
            for r in store.read("SELECT id FROM node_branch WHERE node_id = ?", (node_id,))
        )

    def _adopt(kind: str, temp_id: Any, server_id: int) -> None:
        # A create merged by name into an existing row (persisted per client).
        if _is_temp_id(temp_id):
            mapper.record(f"{kind}:adopted", temp_id, server_id)

    def _adopted(kind: str, key: str) -> bool:
        """Did this op name, by temp ID, a row its create merged into?

        Renaming, moving or deleting it would change another writer's row.
        """
        raw = p.get(key)
        return _is_temp_id(raw) and str(raw) in mapper.maps.get(f"{kind}:adopted", {})

    def _merged_save(kind: str, server_id: int, existed: bool) -> dict[str, Any]:
        """Result of a save by name. If it updated a row that was already
        there, a later rename or delete of the temp ID must not touch it."""
        temp = p.get("temp_id")
        _rec(kind, temp, server_id)
        if existed and _is_temp_id(temp):
            _adopt(kind, temp, server_id)
            return _res(id=server_id, merged=True)
        return _res(id=server_id)

    def _adopted_rename(kind: str, key: str, row: dict[str, Any]) -> bool:
        name = p.get("name")
        return (_adopted(kind, key) and name is not None
                and str(name).strip() not in ("", row["name"]))

    def _shift_delta(kind: str, order: list[int], item: int, delta: int) -> int:
        """Steps that put item before the client's `next_id` (None: last).
        Another writer may have changed which rows "one step" crosses. Fall
        back to the plain step if that row is gone, or for older clients."""
        if "next_id" not in p or item not in order:
            return delta
        rest = [i for i in order if i != item]
        try:
            before = mapper.resolve(kind, p["next_id"])
        except NotFoundError:
            return delta
        if before is None:
            return len(rest) - order.index(item)
        return rest.index(before) - order.index(item) if before in rest else delta

    def _check_named_save(table: str, prefix: str, name: str, profile_id: int | None = None) -> dict[str, Any] | None:
        # Called under the write lock, using the same name comparison as the op.
        if profile_id is not None:
            row = store.read_one("SELECT id FROM planner_context WHERE profile_id = ? AND name = ? COLLATE NOCASE",
                                 (profile_id, name))
        else:
            collate = " COLLATE NOCASE" if table == "voice_readout" else ""
            row = store.read_one(f"SELECT id FROM {table} WHERE name = ?{collate}", (name,))
        temp = p.get("temp_id")
        if temp is not None and not _is_temp_id(temp):
            # Old clients also send their permanent ID on edit. Never recreate
            # a deleted/renamed row or overwrite a replacement with that name.
            if row is None or str(row["id"]) != str(temp):
                return _res("lww_skipped", reason=f"{table} renamed or deleted")
        if row and not lww_wins(store, f"{prefix}:{row['id']}", ts, writer):
            _rec(table, temp, row["id"])
            _adopt(table, temp, row["id"])
            return _res("lww_skipped", reason=f"stale {table} save", id=row["id"],
                        **({"merged": True} if _is_temp_id(temp) else {}))
        return None

    def _type_position(parent: int, fallback: int, moving: int | None = None) -> int | None:
        """Index among parent's subtypes before the client's `next_id` (None: last)."""
        sibs = [t.id for t in T.child_types(store, parent) if t.id != moving]
        try:
            before = mapper.resolve("type", p["next_id"])
        except NotFoundError:
            return fallback
        if before is None:
            return None
        return sibs.index(before) if before in sibs else fallback

    # ---- Nodes --------------------------------------------------------------
    if op_type == "node.create":
        name = str(p.get("name") or "")
        parent_id = mapper.resolve("node", p.get("parent_id"))
        if parent_id is not None and not store.index.is_live(parent_id):
            parent_id = None
            notes_warn.append("parent no longer live; created at top level")
        pos = p.get("position")
        if pos is not None:
            pos = _anchor_position(parent_id, int(pos))
        type_id = mapper.resolve("type", p.get("type_id"))
        if type_id is not None and store.get("type", type_id) is None:
            type_id = ROOT_TYPE_ID
            notes_warn.append("type no longer exists; used Node")
        notes = remap_wikilinks_text(str(p.get("notes") or ""), mapper.node_map())
        with _action(f"Create {name!r}"):
            nid = ops.create_node(store, name, parent_id, pos, type_id=type_id, notes=notes)
            if p.get("tags"):
                ops.add_manual_tags(store, [nid], list(p["tags"]))
            _rec("node", p.get("temp_id"), nid)
        return _res(id=nid)

    if op_type == "node.fill_series":
        # The fill preview: several siblings at once (names chosen on the
        # client: stepped, today, up to today), one undo step.
        names = [str(n) for n in (p.get("names") or [])]
        parent_id = mapper.resolve("node", p.get("parent_id"))
        if parent_id is not None and not store.index.is_live(parent_id):
            parent_id = None
            notes_warn.append("parent no longer live; created at top level")
        pos = p.get("position")
        pos = _anchor_position(parent_id, int(pos)) if pos is not None else None
        type_id = mapper.resolve("type", p.get("type_id"))
        if type_id is not None and store.get("type", type_id) is None:
            type_id = ROOT_TYPE_ID
            notes_warn.append("type no longer exists; used Node")
        tags = [str(t) for t in (p.get("tags") or [])]
        carry_from_id = mapper.resolve("node", p.get("carry_from_id"))
        carry_mode = str(p.get("carry_mode") or "copy")
        if carry_mode not in ops.CARRY_MODES:
            raise ValidationError(f"invalid carry_mode: {carry_mode!r}")
        if carry_from_id is not None and not store.index.is_live(carry_from_id):
            carry_from_id = None
            notes_warn.append("carry-over source no longer live; skipped carry-over")
        carried_nodes: list[int] = []
        carried_defs: list[int] = []
        with _action("Fill series") as tx:
            start = len(tx.ops)
            new_ids = ops.create_series(
                store, names, parent_id, pos, type_id, tags,
                carry_from_id=carry_from_id,
                carry_mode=carry_mode,
                carried_nodes=carried_nodes,
                carried_defs=carried_defs,
            )
            for tid_temp, nid in zip(p.get("temp_ids") or [], new_ids):
                _rec("node", tid_temp, nid)
            carry_digest = p.get("carry_digest")
            carry_ok = carry_digest is None or import_inventory(tx, start)[1] == carry_digest
            carry_temps = p.get("carry_temp_ids") or []
            if carry_ok and len(carry_temps) == len(carried_nodes):
                for tid_temp, nid in zip(carry_temps, carried_nodes):
                    _rec("node", tid_temp, nid)
            carry_def_temps = p.get("carry_def_temp_ids") or []
            if carry_ok and len(carry_def_temps) == len(carried_defs):
                for tid_temp, did in zip(carry_def_temps, carried_defs):
                    _rec("field_def", tid_temp, did)
        return _res(ids=new_ids)

    if op_type == "node.rename":
        nid = mapper.resolve("node", p.get("node_id"))
        assert nid is not None
        if not store.index.is_live(nid):
            return _res("lww_skipped", reason="node not live")
        if not lww_wins(store, f"node:{nid}:name", ts, writer):
            return _res("lww_skipped", reason="stale name")
        name = str(p.get("name") or "")
        with _action(f"Rename to {name!r}") as tx:
            tx.claim_lww(f"node:{nid}:name", "node", nid)
            ops.rename_node(store, nid, name)
        return _res()

    if op_type == "node.set_favourite":
        nid = mapper.resolve("node", p.get("node_id"))
        assert nid is not None
        favourite = p.get("favourite")
        if not isinstance(favourite, bool):
            raise ValidationError("favourite must be a boolean")
        key = f"node:{nid}:favourite"
        with _action("Set node favourite") as tx:
            if not store.index.is_live(nid):
                return _res("lww_skipped", reason="node not live")
            if not lww_wins(store, key, ts, writer):
                return _res("lww_skipped", reason="stale node favourite")
            tx.claim_lww(key, "node", nid)
            ops.set_node_favourite(store, nid, favourite)
        return _res()

    if op_type == "node.set_notes":
        nid = mapper.resolve("node", p.get("node_id"))
        assert nid is not None
        if not store.index.is_live(nid):
            return _res("lww_skipped", reason="node not live")
        if not lww_wins(store, f"node:{nid}:notes", ts, writer):
            return _res("lww_skipped", reason="stale notes")
        notes = remap_wikilinks_text(str(p.get("notes") or "").replace("\r\n", "\n"), mapper.node_map())
        with _action("Edit notes") as tx:
            tx.claim_lww(f"node:{nid}:notes", "node", nid)
            ops.set_notes(store, nid, notes)
        return _res()

    if op_type == "node.edit_subtree":
        # Subtree notes document saved (core/subtreedoc.py): changed names and
        # notes (per-field LWW) plus new nodes, as one undo step. Creates are
        # placed after `after_id` among parent_id's children (else first);
        # both may be temp ids of nodes created earlier in this op.
        renames = {mapper.resolve("node", k): str(v) for k, v in (p.get("renames") or {}).items()}
        notes_in = {mapper.resolve("node", k): str(v) for k, v in (p.get("notes") or {}).items()}
        creates = list(p.get("creates") or [])
        applied = False
        with _action("Edit subtree notes") as tx:
            for nid, name in renames.items():
                if nid is not None and store.index.is_live(nid) and lww_wins(store, f"node:{nid}:name", ts, writer):
                    tx.claim_lww(f"node:{nid}:name", "node", nid)
                    ops.rename_node(store, nid, name)
                    applied = True
            for nid, text in notes_in.items():
                if nid is not None and store.index.is_live(nid) and lww_wins(store, f"node:{nid}:notes", ts, writer):
                    text = remap_wikilinks_text(text.replace("\r\n", "\n"), mapper.node_map())
                    tx.claim_lww(f"node:{nid}:notes", "node", nid)
                    ops.set_notes(store, nid, text)
                    applied = True
            for c in creates:
                try:
                    parent = mapper.resolve("node", c.get("parent_id"))
                except NotFoundError:
                    parent = None   # its new parent was skipped
                if parent is None or not store.index.is_live(parent):
                    notes_warn.append(f"parent of {c.get('name')!r} no longer live; not created")
                    continue
                try:
                    after = mapper.resolve("node", c.get("after_id"))
                except NotFoundError:
                    after = None
                kids = store.index.children(parent)
                if after is None and c.get("after_id") is None:
                    pos = 0
                else:
                    pos = kids.index(after) + 1 if after in kids else len(kids)
                type_id = mapper.resolve("type", c.get("type_id"))
                if type_id is not None and store.get("type", type_id) is None:
                    type_id = None
                text = remap_wikilinks_text(str(c.get("notes") or ""), mapper.node_map())
                nid = ops.create_node(store, str(c.get("name") or ""), parent, pos,
                                      type_id=type_id, notes=text)
                _rec("node", c.get("temp_id"), nid)
                applied = True
        if not applied:
            return _res("lww_skipped", reason="nothing to apply")
        return _res()

    if op_type == "node.set_tags":
        nid = mapper.resolve("node", p.get("node_id"))
        assert nid is not None
        if not store.index.is_live(nid):
            return _res("lww_skipped", reason="node not live")
        if "add" in p or "remove" in p:
            to_add = [normalize_tag(t) for t in (p.get("add") or [])]
            to_rem = [normalize_tag(t) for t in (p.get("remove") or [])]
        else:
            want = {normalize_tag(t) for t in (p.get("tags") or [])}
            have = {
                r["tag"]
                for r in store.read(
                    "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual'", (nid,)
                )
            }
            to_add = sorted(want - have)
            to_rem = sorted(have - want)
        win_add = [t for t in to_add if lww_wins(store, f"ntag:{nid}:{t}", ts, writer)]
        win_rem = [t for t in to_rem if lww_wins(store, f"ntag:{nid}:{t}", ts, writer)]
        if not win_add and not win_rem:
            return _res("lww_skipped", reason="stale tags")
        with _action("Edit tags") as tx:
            for tag in win_add + win_rem:
                tx.claim_lww(f"ntag:{nid}:{tag}", "node_tag", {"node_id": nid, "tag": tag, "source": "manual"})
            if win_rem:
                ops.remove_manual_tags(store, [nid], win_rem)
            if win_add:
                ops.add_manual_tags(store, [nid], win_add)
        return _res()

    if op_type == "node.bulk_tags":
        ids = mapper.resolve_list("node", p.get("ids") or [])
        live_ids = [i for i in ids if store.index.is_live(i)]
        if not live_ids:
            return _res("lww_skipped", reason="no live nodes")
        to_add = [normalize_tag(t) for t in (p.get("add") or [])]
        to_rem = [normalize_tag(t) for t in (p.get("remove") or [])]
        if not to_add and not to_rem:
            return _res("lww_skipped", reason="no tag changes")
        changed = False
        with _action("Edit tags") as tx:
            for nid in live_ids:
                win_rem = [t for t in to_rem if lww_wins(store, f"ntag:{nid}:{t}", ts, writer)]
                win_add = [t for t in to_add if lww_wins(store, f"ntag:{nid}:{t}", ts, writer)]
                for tag in win_add + win_rem:
                    tx.claim_lww(f"ntag:{nid}:{tag}", "node_tag", {"node_id": nid, "tag": tag, "source": "manual"})
                if win_rem:
                    ops.remove_manual_tags(store, [nid], win_rem)
                    changed = True
                if win_add:
                    ops.add_manual_tags(store, [nid], win_add)
                    changed = True
        if not changed:
            return _res("lww_skipped", reason="stale tags")
        return _res()

    if op_type in ("node.paste_outline", "node.import_text"):
        from treenode.io import FORMATS as IO_FORMATS, import_text
        outline = op_type == "node.paste_outline"
        fmt = "txt" if outline else str(p.get("fmt") or "").lower().strip()
        if fmt not in IO_FORMATS:
            raise ValidationError(f"unknown import format {fmt!r}")
        parent_id = mapper.resolve("node", p.get("parent_id"))
        if parent_id is not None and not store.index.is_live(parent_id):
            parent_id = None
        target_id = mapper.resolve("node", p.get("target_id"))
        if target_id is not None and not store.index.is_live(target_id):
            target_id = None
        where = p.get("where")
        if where in ("below", "above") and target_id is None and p.get("target_id") is not None:
            # The sibling it was put next to is gone: stay under the same parent.
            where = None
        elif where in ("below", "above", "child") and target_id is None and parent_id is None:
            where = "top"
        pos = int(p["position"]) if not outline and p.get("position") is not None else None
        merge = not outline and bool(p.get("merge", False))
        merge_key = None if outline else p.get("merge_key")
        text = str(p.get("text") or "")
        if not text.strip():
            return _res("lww_skipped", reason="empty outline" if outline else "empty import")
        label = f"Merge {fmt}" if (merge or merge_key) else f"Import {fmt}"
        cur = str(p.get("default_currency") or default_currency)
        with _action(label) as tx:
            start = len(tx.ops)
            new_ids = import_text(
                store, fmt, text, parent_id=parent_id,
                position=pos, where=where, target_id=target_id,
                merge=merge, merge_key=merge_key,
                default_currency=cur,
            )
            # Old clients omit import_ids. Refuse ambiguous matches if a
            # concurrent merge or schema change altered which rows got created.
            temps = p.get("import_ids")
            if temps is not None:
                actual, digest = import_inventory(tx, start)
                if (not isinstance(temps, dict) or temps.keys() != actual.keys()
                        or digest != p.get("import_digest")):
                    raise ValidationError("import created different rows on the server")
                for kind, ids in actual.items():
                    values = temps[kind]
                    if (not isinstance(values, list) or len(values) != len(ids)
                            or not all(isinstance(v, int) and v < 0 for v in values)
                            or len(set(values)) != len(values)):
                        raise ValidationError("invalid temporary IDs for import")
                for kind, ids in actual.items():
                    for temp, real in zip(temps[kind], ids, strict=True):
                        _rec(kind, temp, real)
            nmap = mapper.node_map()
            if nmap:
                touched_nodes: set[int] = set()
                touched_defs: set[int] = set()
                touched_fvs: set[tuple[int, int]] = set()
                for op in tx.ops[start:]:
                    t = op["t"]
                    if op["op"] == "d":
                        continue
                    row = op["pk"] if op["op"] == "u" else op["row"]
                    if t == "node":
                        touched_nodes.add(row["id"])
                    elif t == "field_def":
                        touched_defs.add(row["id"])
                    elif t == "field_value":
                        touched_fvs.add((row["node_id"], row["field_def_id"]))
                for nid in touched_nodes:
                    nrow = tx.get("node", nid)
                    if nrow is not None and isinstance(nrow.get("notes"), str):
                        updated = remap_wikilinks_text(nrow["notes"], nmap)
                        if updated != nrow["notes"]:
                            tx.update("node", nid, {"notes": updated})
                for did in touched_defs:
                    drow = tx.get("field_def", did)
                    if drow is not None and isinstance(drow.get("default_value"), str):
                        updated = remap_field_default(drow["kind"], drow["default_value"], nmap)
                        if updated != drow["default_value"]:
                            tx.update("field_def", did, {"default_value": updated})
                for nid, did in touched_fvs:
                    fvrow = tx.get("field_value", {"node_id": nid, "field_def_id": did})
                    drow = tx.get("field_def", did)
                    if fvrow is None or drow is None or not isinstance(fvrow.get("value_text"), str):
                        continue
                    if drow["kind"] == "node_link" and fvrow["value_text"] in nmap:
                        mapped = nmap[fvrow["value_text"]]
                        tx.update(
                            "field_value",
                            {"node_id": nid, "field_def_id": did},
                            {"value_text": str(mapped), "value_num": mapped},
                        )
                    elif drow["kind"] == "text":
                        updated = remap_wikilinks_text(fvrow["value_text"], nmap)
                        if updated != fvrow["value_text"]:
                            tx.update(
                                "field_value",
                                {"node_id": nid, "field_def_id": did},
                                {"value_text": updated},
                            )
        return _res(ids=new_ids)

    if op_type == "node.change_type":
        ids = mapper.resolve_list("node", p.get("ids") or ([p["node_id"]] if "node_id" in p else []))
        tid = mapper.resolve("type", p.get("type_id"))
        assert tid is not None
        if store.get("type", tid) is None:
            return _res("lww_skipped", reason="type deleted")
        live_win = [
            i for i in ids
            if store.index.is_live(i) and lww_wins(store, f"node:{i}:type_id", ts, writer)
        ]
        if not live_win:
            return _res("lww_skipped", reason="stale type change")
        cur = str(p.get("default_currency") or default_currency)
        with _action(f"Change type of {len(live_win)} node(s)") as tx:
            for nid in live_win:
                tx.claim_lww(f"node:{nid}:type_id", "node", nid)
            ops.change_node_type(store, live_win, tid, default_currency=cur)
        return _res()

    if op_type == "node.move":
        ids = mapper.resolve_list("node", p.get("ids") or [])
        parent_id = mapper.resolve("node", p.get("parent_id"))
        pos = int(p["position"]) if p.get("position") is not None else None
        if parent_id is not None and not store.index.is_live(parent_id):
            return _res("lww_skipped", reason="target parent not live")
        if pos is not None:
            pos = _anchor_position(parent_id, pos, tuple(ids))
        live_win = [
            i for i in ids
            if store.index.is_live(i)
            and lww_wins(store, f"node:{i}:parent_id", ts, writer)
            and (
                (pos is None and store.index.get(i).parent_id != parent_id)
                or lww_wins(store, f"node:{i}:position", ts, writer)
            )
        ]
        if not live_win:
            return _res("lww_skipped", reason="stale move")
        with _action(f"Move {len(live_win)} node(s)"):
            ops.move_nodes(store, live_win, parent_id, pos)
        return _res()

    if op_type == "node.shift":
        ids = mapper.resolve_list("node", p.get("ids") or ([p["node_id"]] if "node_id" in p else []))
        delta = int(p.get("delta", 0))
        live_win = [
            i for i in ids
            if store.index.is_live(i) and lww_wins(store, f"node:{i}:position", ts, writer)
        ]
        if not live_win:
            return _res("lww_skipped", reason="stale shift")
        parents, befores = p.get("parent_ids"), p.get("before_ids")
        with _action("Move up" if delta < 0 else "Move down"):
            if not (isinstance(parents, list) and isinstance(befores, list)
                    and len(parents) == len(befores) == len(ids)):
                ops.shift_nodes(store, live_win, delta)  # older clients
                return _res()
            # Replay in reverse destination order so each following sibling
            # is already in place. A shift must never reparent the node.
            eligible = set(live_win)
            applied = False
            for nid, rp, rb in zip(reversed(ids), reversed(parents), reversed(befores), strict=True):
                if nid not in eligible:
                    continue
                parent = mapper.resolve("node", rp)
                before = mapper.resolve("node", rb)
                sibs = store.index.children(parent)
                if nid not in sibs or before == nid or (before is not None and before not in sibs):
                    notes_warn.append(f"node {nid}: shift target changed; left in place")
                    continue
                pos = sibs.index(before) if before is not None else len(sibs)
                if sibs.index(nid) + 1 != pos:
                    ops.move_nodes(store, [nid], parent, pos, touch=False)
                applied = True
        if not applied:
            return _res("lww_skipped", reason="shift target changed")
        return _res()

    if op_type == "node.indent":
        raw_ids = p.get("ids") or ([p["node_id"]] if "node_id" in p else [])
        ids = mapper.resolve_list("node", raw_ids)
        live_win = [
            i for i in ids
            if store.index.is_live(i) and lww_wins(store, f"node:{i}:parent_id", ts, writer)
        ]
        if not live_win:
            return _res("lww_skipped", reason="stale indent")
        # The parent each node went under on the client. Indent means "under
        # the previous sibling", and another writer may have inserted or moved
        # a sibling since, which would put the node under a different parent.
        targets: dict[int, int | None] = {}
        raw_parents = p.get("parent_ids")
        if isinstance(raw_parents, list) and len(raw_parents) == len(raw_ids):
            for raw, raw_parent in zip(raw_ids, raw_parents, strict=True):
                try:
                    targets[mapper.resolve("node", raw)] = mapper.resolve("node", raw_parent)
                except NotFoundError:
                    targets[mapper.resolve("node", raw)] = None
        if not targets:
            with _action(f"Indent {len(live_win)} node(s)"):
                ops.indent_nodes(store, live_win)
            return _res()
        changed = False
        with _action(f"Indent {len(live_win)} node(s)") as tx:
            for nid in store.index.topmost(live_win):
                want = targets.get(nid)
                cur_parent = store.index.get(nid).parent_id
                if want == cur_parent:
                    continue  # not indented on the client either
                if (want is None or not store.index.is_live(want)
                        or nid == want or nid in store.index.ancestors(want)):
                    notes_warn.append(f"node {nid}: indent target gone; left in place")
                    continue
                sibs = store.index.children(cur_parent)
                i = sibs.index(nid)
                if i > 0 and sibs[i - 1] == want:
                    ops.indent_nodes(store, [nid])
                else:
                    ops.move_nodes(store, [nid], want, None, touch=False)
                    tx.update("node", want, {"expanded": 1})
                changed = True
        if not changed:
            return _res("lww_skipped", reason="indent target changed")
        return _res()

    if op_type == "node.outdent":
        raw_ids = p.get("ids") or ([p["node_id"]] if "node_id" in p else [])
        ids = mapper.resolve_list("node", raw_ids)
        live_win = [
            i for i in ids
            if store.index.is_live(i) and lww_wins(store, f"node:{i}:parent_id", ts, writer)
        ]
        if not live_win:
            return _res("lww_skipped", reason="stale outdent")
        raw_parents, raw_befores = p.get("parent_ids"), p.get("before_ids")
        if not (isinstance(raw_parents, list) and isinstance(raw_befores, list)
                and len(raw_parents) == len(raw_befores) == len(raw_ids)):
            # Older clients: "after its current parent", resolved here.
            with _action(f"Outdent {len(live_win)} node(s)"):
                ops.outdent_nodes(store, live_win)
            return _res()
        # Where the client put each node. Its parent here may have changed
        # since (moved by another writer), and "after the parent" with it.
        dest: dict[int, tuple[Any, Any]] = {}
        for raw, rp, rb in zip(raw_ids, raw_parents, raw_befores, strict=True):
            dest[mapper.resolve("node", raw)] = (rp, rb)
        changed = False
        with _action(f"Outdent {len(live_win)} node(s)"):
            # A sibling can be anchored to the next sibling in the same move.
            # Place that sibling first, just as outdent_nodes does locally.
            for nid in reversed(store.index.topmost(live_win)):
                rp, rb = dest[nid]
                try:
                    want = mapper.resolve("node", rp)
                except NotFoundError:
                    want = -1
                cur_parent = store.index.get(nid).parent_id
                if want == cur_parent:
                    continue  # not outdented on the client either
                if want is not None and (want == -1 or not store.index.is_live(want)
                                         or want == nid or nid in store.index.ancestors(want)):
                    notes_warn.append(f"node {nid}: outdent target gone; left in place")
                    continue
                kids = store.index.children(want)
                try:
                    before = mapper.resolve("node", rb)
                except NotFoundError:
                    before = -1
                if before is not None and before in kids and before != nid:
                    pos: int | None = kids.index(before)
                elif cur_parent in kids:
                    pos = kids.index(cur_parent) + 1
                else:
                    pos = None
                ops.move_nodes(store, [nid], want, pos, touch=False)
                changed = True
        if not changed:
            return _res("lww_skipped", reason="outdent target changed")
        return _res()

    if op_type == "node.sort":
        parent_id = mapper.resolve("node", p.get("parent_id"))
        if parent_id is not None and not store.index.is_live(parent_id):
            return _res("lww_skipped", reason="parent not live")
        key = str(p.get("key") or "name")
        desc = bool(p.get("descending", False))
        # A sort reorders every child. If any child was moved or placed after
        # it (another writer's later reorder), that order wins.
        if any(
            not lww_wins(store, f"node:{c}:{col}", ts, writer)
            for c in store.index.children(parent_id)
            for col in ("position", "parent_id")
        ):
            return _res("lww_skipped", reason="children reordered since sort")
        with _action(f"Sort by {key}"):
            ops.sort_children(store, parent_id, key=key, descending=desc)
        return _res()

    if op_type == "node.clone":
        ids = mapper.resolve_list("node", p.get("ids") or ([p["node_id"]] if "node_id" in p else []))
        live_ids = [i for i in ids if store.index.is_live(i)]
        if not live_ids:
            return _res("lww_skipped", reason="source node not live")
        if "parent_id" in p:
            parent_id = mapper.resolve("node", p.get("parent_id"))
            pos = int(p["position"]) if p.get("position") is not None else None
            if pos is not None:
                pos = _anchor_position(parent_id, pos)
            if parent_id is not None and not store.index.is_live(parent_id):
                parent_id = None
                pos = None
                notes_warn.append("parent no longer live; cloned at top level")
        else:
            e = store.index.get(live_ids[0])
            parent_id = e.parent_id
            pos = e.position + 1
        deep = bool(p.get("deep", True))
        all_nodes: list[int] = []
        all_defs: list[int] = []
        with _action(f"Clone {len(live_ids)} node(s)") as tx:
            start = len(tx.ops)
            new_ids = ops.clone_nodes(
                store, live_ids, parent_id, pos, deep=deep,
                node_ids_out=all_nodes, def_ids_out=all_defs,
            )
            clone_digest = p.get("clone_digest")
            digest_ok = clone_digest is None or import_inventory(tx, start)[1] == clone_digest
            temp_node_ids = p.get("temp_node_ids")
            if digest_ok and isinstance(temp_node_ids, list) and len(temp_node_ids) == len(all_nodes):
                for tid_temp, sid in zip(temp_node_ids, all_nodes):
                    _rec("node", tid_temp, sid)
            elif len(live_ids) == len(ids):
                temp_ids = p.get("temp_ids")
                if isinstance(temp_ids, list) and len(temp_ids) == len(new_ids):
                    for tid_temp, sid in zip(temp_ids, new_ids):
                        _rec("node", tid_temp, sid)
                elif p.get("temp_id") is not None and len(new_ids) == 1:
                    _rec("node", p["temp_id"], new_ids[0])
            temp_def_ids = p.get("temp_def_ids")
            if digest_ok and isinstance(temp_def_ids, list) and len(temp_def_ids) == len(all_defs):
                for did_temp, sdid in zip(temp_def_ids, all_defs):
                    _rec("field_def", did_temp, sdid)
        return _res(ids=new_ids)

    if op_type == "node.trash":
        ids = mapper.resolve_list("node", p.get("ids") or ([p["node_id"]] if "node_id" in p else []))
        live_win = [
            i for i in ids
            if store.index.is_live(i) and lww_wins(store, f"node:{i}:deleted_at", ts, writer)
        ]
        # Trashing takes the whole subtree. Keep a root whose subtree gained a
        # node (created or moved in) after the trash was made.
        grown = [
            i for i in live_win
            if _lww_newer(store, [f"node:{d}:parent_id" for d in store.index.descendants(i)], ts, writer)
        ]
        live_win = [i for i in live_win if i not in grown]
        if grown:
            notes_warn.append(f"kept {len(grown)} node(s) that gained children since")
        claim_only = [
            i for i in ids
            if not store.index.is_live(i)
            and (r := store.get("node", i)) is not None
            and r["deleted_at"] is not None
            and lww_wins(store, f"node:{i}:deleted_at", ts, writer)
        ]
        if not live_win and not claim_only:
            return _res("lww_skipped", reason="already trashed or stale")
        with _action(f"Delete {len(live_win) or len(claim_only)} node(s)") as tx:
            for i in live_win + claim_only:
                tx.claim_lww(f"node:{i}:deleted_at", "node", i)
            if live_win:
                ops.trash_nodes(store, live_win)
        return _res()

    if op_type == "node.restore":
        ids = mapper.resolve_list("node", p.get("ids") or ([p["node_id"]] if "node_id" in p else []))
        win = [
            i for i in ids
            if (r := store.get("node", i)) is not None
            and r["deleted_at"] is not None
            and lww_wins(store, f"node:{i}:deleted_at", ts, writer)
        ]
        claim_only = [
            i for i in ids
            if store.index.is_live(i)
            and lww_wins(store, f"node:{i}:deleted_at", ts, writer)
        ]
        if not win and not claim_only:
            return _res("lww_skipped", reason="already restored or gone")
        with _action(f"Restore {len(win) or len(claim_only)} node(s)") as tx:
            for i in win + claim_only:
                tx.claim_lww(f"node:{i}:deleted_at", "node", i)
            if win:
                ops.restore_nodes(store, win)
        return _res()

    if op_type == "node.restore_to":
        ids = mapper.resolve_list("node", p.get("ids") or [])
        parent_id = mapper.resolve("node", p.get("parent_id"))
        pos = int(p["position"]) if p.get("position") is not None else None
        if parent_id is not None and not store.index.is_live(parent_id):
            parent_id = None
        win = [
            i for i in ids
            if store.get("node", i) is not None
            and store.get("node", i)["deleted_at"] is not None  # type: ignore[index]
            and lww_wins(store, f"node:{i}:deleted_at", ts, writer)
        ]
        if not win:
            return _res("lww_skipped", reason="nothing to restore")
        if pos is not None:
            pos = _anchor_position(parent_id, pos, tuple(win))
        with _action(f"Paste {len(win)} node(s)"):
            ops.restore_nodes_to(store, win, parent_id, pos)
        return _res()

    if op_type == "node.purge":
        ids = mapper.resolve_list("node", p.get("ids") or ([p["node_id"]] if "node_id" in p else []))
        trashed = [
            i for i in ids
            if (r := store.get("node", i)) is not None and r["deleted_at"] is not None
            and lww_wins(store, f"node:{i}:deleted_at", ts, writer)
        ]
        if not trashed:
            return _res("lww_skipped", reason="already purged or restored")
        with _action(f"Purge {len(trashed)} node(s)"):
            ops.purge_nodes(store, trashed)
        return _res()

    if op_type == "trash.empty":
        items = ops.trash_items(store)
        if not items:
            return _res(purged=0)
        trashed = [
            r["id"] for r in items
            if lww_wins(store, f"node:{r['id']}:deleted_at", ts, writer)
        ]
        if not trashed:
            return _res("lww_skipped", reason="trash has newer items")
        with _action("Empty trash"):
            ops.purge_nodes(store, trashed)
        return _res(purged=len(trashed))

    if op_type == "trash.restore_batch":
        batch = int(p.get("batch", 0))
        ids = [r["id"] for r in store.read("SELECT id FROM node WHERE deleted_batch = ? AND deleted_at IS NOT NULL", (batch,))]
        win = [i for i in ids if lww_wins(store, f"node:{i}:deleted_at", ts, writer)]
        if not win:
            return _res("lww_skipped", reason="batch already restored or gone")
        with _action(f"Restore batch {batch}"):
            ops.restore_nodes(store, win)
        return _res(restored=len(win))

    # ---- Fields & Values ----------------------------------------------------
    if op_type == "field_def.add":
        owner_kind = str(p.get("owner_kind") or "node")
        owner_id = mapper.resolve("type" if owner_kind == "type" else "node", p.get("owner_id"))
        assert owner_id is not None
        name = str(p.get("name") or "").strip()
        kind = str(p.get("kind") or "string")
        opts = _extract_field_opts(p, mapper, kind)
        cur = str(p.get("default_currency") or default_currency)
        # Never bind a temporary field_def ID to an existing or inherited field:
        # follow-up edits or deletes on the temp ID would mutate/delete the
        # unrelated (or global type-level) field.
        existing_def = None
        if owner_kind == "node":
            if not store.index.is_live(owner_id):
                return _res("lww_skipped", reason="owner node not live")
            existing_def = next(
                (d for d in ops.node_fields(store, owner_id) if d.name.casefold() == name.casefold()),
                None,
            )
        else:
            if store.get("type", owner_id) is None:
                return _res("lww_skipped", reason="owner type deleted")
            existing_def = next(
                (d for d in T.effective_type_fields(store, owner_id) if d.name.casefold() == name.casefold()),
                None,
            )
        if existing_def is not None:
            return _res("lww_skipped", reason=f"field {name!r} already exists")

        with _action(f"Add field {name!r}") as tx:
            did = ops.add_field_def(store, owner_kind, owner_id, name, kind, default_currency=cur, **opts)
            raw_val = p.get("value")
            if owner_kind == "node" and raw_val is not None and str(raw_val).strip() != "":
                val = _resolve_field_value_input(store, mapper, Kind(kind), raw_val)
                if lww_wins(store, f"fv:{owner_id}:{did}", ts, writer):
                    tx.claim_lww(f"fv:{owner_id}:{did}", "field_value", {"node_id": owner_id, "field_def_id": did})
                    ops.set_field_value(store, owner_id, did, val, default_currency=cur)
            _rec("field_def", p.get("temp_id"), did)
        return _res(id=did)

    if op_type == "field_def.add_link_pair":
        source = mapper.resolve("node", p.get("src_node_id"))
        target = mapper.resolve("node", p.get("dst_node_id"))
        if source is None or target is None:
            raise ValidationError("two nodes are required for a bidirectional link")
        name = str(p.get("name") or "")
        with _action(f"Add bidirectional link {name!r}"):
            source_def, target_def = ops.add_bidirectional_node_link(store, source, target, name)
            _rec("field_def", p.get("src_temp_id"), source_def)
            _rec("field_def", p.get("dst_temp_id"), target_def)
        return _res()

    if op_type == "field_def.update":
        did = mapper.resolve("field_def", p.get("def_id"))
        assert did is not None
        current = store.get("field_def", did)
        if current is None:
            return _res("lww_skipped", reason="field_def deleted")
        if not lww_wins(store, f"fdef:{did}", ts, writer):
            return _res("lww_skipped", reason="stale field_def update")
        kind = p.get("kind") or current["kind"]
        # Kind changes convert every existing value, sometimes irreversibly
        # (e.g. datetime to date). The definition's stamp alone isn't enough.
        if kind != current["kind"] and _field_has_newer_values(store, did, ts, writer):
            return _res("lww_skipped", reason="field has newer values")
        opts = _extract_field_opts(p, mapper, kind)
        # Changing a literal into a link gives the same default text a new
        # meaning, even if the client sent only the kind change.
        if kind != current["kind"] and "default_value" not in opts and current["default_value"] is not None:
            opts["default_value"] = remap_field_default(
                kind, current["default_value"], mapper.node_map(), require_mapped=True,
            )
        cur = str(p.get("default_currency") or default_currency)
        with _action("Edit field") as tx:
            tx.claim_lww(f"fdef:{did}", "field_def", did)
            ops.update_field_def(
                store,
                did,
                name=p.get("name"),
                kind=p.get("kind"),
                date_conversions=p.get("date_conversions"),
                default_currency=cur,
                **opts,
            )
            if kind != current["kind"] and kind in ("node_link", "text"):
                nmap = mapper.node_map()
                for v in tx.read("SELECT * FROM field_value WHERE field_def_id = ?", (did,)):
                    vt = v["value_text"]
                    if not isinstance(vt, str):
                        continue
                    if kind == "node_link":
                        mapped_text = remap_field_default("node_link", vt, nmap, require_mapped=True)
                        if mapped_text != vt:
                            mapped_int = int(mapped_text)
                            tx.update(
                                "field_value",
                                {"node_id": v["node_id"], "field_def_id": did},
                                {"value_text": mapped_text, "value_num": mapped_int},
                            )
                    elif nmap:
                        updated = remap_wikilinks_text(vt, nmap)
                        if updated != vt:
                            tx.update(
                                "field_value",
                                {"node_id": v["node_id"], "field_def_id": did},
                                {"value_text": updated},
                            )
        return _res()

    if op_type == "field_def.delete":
        did = mapper.resolve("field_def", p.get("def_id"))
        assert did is not None
        if store.get("field_def", did) is None:
            return _res("lww_skipped", reason="already deleted")
        if not lww_wins(store, f"fdef:{did}", ts, writer):
            return _res("lww_skipped", reason="stale field_def delete")
        # Deleting a field deletes every value of it, including values
        # another writer set after the delete was made.
        if _field_has_newer_values(store, did, ts, writer) or _lww_newer(store, [
            # Subtypes' overrides of a type field are deleted with it.
            f"fdef:{r['id']}" for r in store.read(
                "SELECT id FROM field_def WHERE overrides_def_id = ?", (did,))
        ], ts, writer):
            return _res("lww_skipped", reason="field has newer values or overrides")
        with _action("Delete field"):
            ops.delete_field_def(store, did)
        return _res()

    if op_type == "field_def.override":
        tid = mapper.resolve("type", p.get("type_id"))
        base_did = mapper.resolve("field_def", p.get("base_def_id"))
        assert tid is not None and base_did is not None
        base = store.get("field_def", base_did)
        if store.get("type", tid) is None or base is None:
            return _res("lww_skipped", reason="type or field deleted")
        existing_ovr = store.read_one(
            "SELECT id FROM field_def WHERE owner_kind = 'type' AND owner_id = ? AND overrides_def_id = ?",
            (tid, base_did),
        )
        if existing_ovr is not None and not lww_wins(store, f"fdef:{existing_ovr['id']}", ts, writer):
            return _res("lww_skipped", reason="stale field override")
        opts = {} if p.get("reset") else _extract_field_opts(p, mapper, base["kind"])
        cur = str(p.get("default_currency") or default_currency)
        with _action("Override field") as tx:
            start = len(tx.ops)
            if existing_ovr is not None and not p.get("reset"):
                tx.claim_lww(f"fdef:{existing_ovr['id']}", "field_def", existing_ovr["id"])
            ops.set_field_override(store, tid, base_did, default_currency=cur, **opts)
            if p.get("temp_id") is not None:
                created_dids = [o["row"]["id"] for o in tx.ops[start:] if o["op"] == "i" and o["t"] == "field_def"]
                if len(created_dids) == 1:
                    _rec("field_def", p.get("temp_id"), created_dids[0])
        return _res()

    if op_type == "field_def.promote":
        adhoc_did = mapper.resolve("field_def", p.get("adhoc_def_id"))
        assert adhoc_did is not None
        if store.get("field_def", adhoc_did) is None:
            return _res("lww_skipped", reason="field deleted")
        if not lww_wins(store, f"fdef:{adhoc_did}", ts, writer):
            # Renamed or retyped after the promote: it would promote the new definition.
            return _res("lww_skipped", reason="stale field promote")
        tid = mapper.resolve("type", p.get("type_id"))
        cur = str(p.get("default_currency") or default_currency)
        with _action("Promote field"):
            new_did = ops.promote_field(store, adhoc_did, tid, default_currency=cur)
            _rec("field_def", p.get("temp_id"), new_did)
        return _res(id=new_did)

    if op_type == "field_def.move_to_node":
        src = mapper.resolve("node", p.get("src_node_id"))
        did = mapper.resolve("field_def", p.get("def_id"))
        dst = mapper.resolve("node", p.get("dst_node_id"))
        assert src is not None and did is not None and dst is not None
        if not store.index.is_live(src) or not store.index.is_live(dst):
            return _res("lww_skipped", reason="node not live")
        drow = store.get("field_def", did)
        if drow is None:
            return _res("lww_skipped", reason="field_def deleted")
        if drow["owner_kind"] == "node" and not lww_wins(store, f"fdef:{did}", ts, writer):
            return _res("lww_skipped", reason="stale field move")
        if not lww_wins(store, f"fv:{src}:{did}", ts, writer):
            return _res("lww_skipped", reason="stale field value move")
        with _action("Move field") as tx:
            start = len(tx.ops)
            new_did = ops.move_field_to_node(store, src, did, dst)
            if any(o["op"] == "i" and o["t"] == "field_def" and o["row"]["id"] == new_did for o in tx.ops[start:]):
                _rec("field_def", p.get("temp_id"), new_did)
        return _res(id=new_did)

    if op_type == "field_def.bulk_add":
        ids = mapper.resolve_list("node", p.get("ids") or [])
        live_ids = [i for i in ids if store.index.is_live(i)]
        # Older queues included skipped owners in ids. Their per-owner
        # temporary IDs record exactly where the client added a field.
        temp_ids = p.get("temp_ids")
        requested = {}
        if isinstance(temp_ids, dict) and temp_ids:
            requested = {mapper.resolve("node", k): v for k, v in temp_ids.items()}
            live_ids = [nid for nid in live_ids if nid in requested]
        if not live_ids:
            return _res("lww_skipped", reason="no live nodes")
        name = str(p.get("name") or "")
        kind = str(p.get("kind") or "string")
        opts = _extract_field_opts(p, mapper, kind)
        cur = str(p.get("default_currency") or default_currency)
        raw_val = p.get("value")
        val = (
            _resolve_field_value_input(store, mapper, Kind(kind), raw_val)
            if raw_val is not None and str(raw_val).strip() != ""
            else raw_val
        )
        with _action(f"Add field {name!r}") as tx:
            start = len(tx.ops)
            added, skipped = ops.add_adhoc_field_to_many(
                store, live_ids, name, kind, val, default_currency=cur, **opts
            )
            # A skipped owner may have a different, concurrently created
            # field with the same name. Never redirect follow-up edits to it.
            for change in tx.ops[start:]:
                if change["op"] == "i" and change["t"] == "field_def":
                    row = change["row"]
                    if row["owner_kind"] == "node" and row["name"].casefold() == name.strip().casefold():
                        _rec("field_def", requested.get(row["owner_id"]), row["id"])
        return _res(added=added, skipped=skipped)

    if op_type == "field_def.bulk_delete":
        ids = mapper.resolve_list("node", p.get("ids") or [])
        name = str(p.get("name") or "")
        key = name.strip().casefold()
        # New clients pair each owner with the exact field removed locally.
        # Older clients only send names, so also enforce the single-delete LWW check.
        expected = p.get("def_ids")
        if "def_ids" in p and (not isinstance(expected, list) or len(expected) != len(ids)):
            raise ValidationError("expected one field id per node")
        live_ids = []
        for i, nid in enumerate(ids):
            if not store.index.is_live(nid):
                continue
            if expected is None:
                did = next((d.id for d in T.own_field_defs(store, "node", nid)
                            if d.name.casefold() == key), None)
            else:
                try:
                    did = mapper.resolve("field_def", expected[i])
                except NotFoundError:
                    continue
                row = store.get("field_def", did) if did is not None else None
                if (not row or row["owner_kind"] != "node" or row["owner_id"] != nid
                        or row["name"].casefold() != key):
                    continue
            # The value goes too: keep a field whose value is newer (S28).
            if (did is not None and lww_wins(store, f"fdef:{did}", ts, writer)
                    and lww_wins(store, f"fv:{nid}:{did}", ts, writer)):
                live_ids.append(nid)
        if not live_ids:
            return _res("lww_skipped", reason="fields changed or already absent")
        with _action(f"Delete field {name!r}"):
            try:
                n = ops.delete_adhoc_field_from_many(store, live_ids, name)
            except ValidationError:
                return _res("lww_skipped", reason="field already absent")
        return _res(deleted=n)

    if op_type == "field_value.set":
        nid = mapper.resolve("node", p.get("node_id"))
        did = mapper.resolve("field_def", p.get("def_id"))
        assert nid is not None and did is not None
        if not store.index.is_live(nid):
            return _res("lww_skipped", reason="node not live")
        d = next((x for x in ops.node_fields(store, nid) if x.id == did), None)
        if d is None:
            return _res("lww_skipped", reason="field not on node")
        # A literal name or number can become a link when parsed against a
        # different definition. Older clients omit the original kind.
        if p.get("value_kind", d.kind.value) != d.kind.value:
            return _res("lww_skipped", reason="field kind changed")
        if not lww_wins(store, f"fv:{nid}:{did}", ts, writer):
            return _res("lww_skipped", reason="stale field value")
        raw_val = p.get("value")
        cur = str(p.get("default_currency") or default_currency)
        val = _resolve_field_value_input(store, mapper, d.kind, raw_val)
        with _action("Set field") as tx:
            tx.claim_lww(f"fv:{nid}:{did}", "field_value", {"node_id": nid, "field_def_id": did})
            ops.set_field_value(store, nid, did, val, default_currency=cur)
        return _res()

    if op_type == "field_value.clear":
        nid = mapper.resolve("node", p.get("node_id"))
        did = mapper.resolve("field_def", p.get("def_id"))
        assert nid is not None and did is not None
        if not store.index.is_live(nid):
            return _res("lww_skipped", reason="node not live")
        if not lww_wins(store, f"fv:{nid}:{did}", ts, writer):
            return _res("lww_skipped", reason="stale field clear")
        with _action("Clear field") as tx:
            tx.claim_lww(f"fv:{nid}:{did}", "field_value", {"node_id": nid, "field_def_id": did})
            ops.clear_field_value(store, nid, did)
        return _res()

    if op_type == "sheet.update":
        nid = mapper.resolve("node", p.get("node_id"))
        did = mapper.resolve("field_def", p.get("def_id"))
        assert nid is not None and did is not None
        if not store.index.is_live(nid):
            return _res("lww_skipped", reason="node not live")
        d = next((x for x in ops.node_fields(store, nid) if x.id == did), None)
        if d is None:
            return _res("lww_skipped", reason="field not on node")
        if not lww_wins(store, f"fv:{nid}:{did}", ts, writer):
            return _res("lww_skipped", reason="stale sheet update")
        raw = p.get("sheet_json")
        if not isinstance(raw, str):
            raw = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
        label = str(p.get("label") or "Edit spreadsheet")
        with _action(label) as tx:
            tx.claim_lww(f"fv:{nid}:{did}", "field_value", {"node_id": nid, "field_def_id": did})
            ops.update_sheet(store, nid, did, raw, label=label)
        return _res()

    # ---- Types --------------------------------------------------------------
    if op_type == "type.create":
        name = str(p.get("name") or "").strip()
        parent_id = mapper.resolve("type", p.get("parent_id"))
        if parent_id is None or store.get("type", parent_id) is None:
            parent_id = ROOT_TYPE_ID
        pos = int(p["position"]) if p.get("position") is not None else None
        if pos is not None and "next_id" in p:
            pos = _type_position(parent_id, pos)
        # Deduplicate concurrent creation of same type name
        existing = store.read_one("SELECT id FROM type WHERE name = ? COLLATE NOCASE", (name,))
        if existing is not None:
            # Nodes and fields queued against the temp ID join the existing
            # type, but it belongs to another writer: see _adopted().
            _rec("type", p.get("temp_id"), existing["id"])
            _adopt("type", p.get("temp_id"), existing["id"])
            return _res(id=existing["id"], merged=True)
        with _action(f"Create type {name!r}"):
            tid = ops.create_type(
                store,
                name,
                parent_id,
                position=pos,
                icon=p.get("icon"),
                color=p.get("color"),
            )
            _rec("type", p.get("temp_id"), tid)
        return _res(id=tid)

    if op_type.startswith("type.") and _adopted("type", "type_id"):
        return _res("lww_skipped", reason="merged into an existing type")

    if op_type == "type.rename":
        tid = mapper.resolve("type", p.get("type_id"))
        assert tid is not None
        if store.get("type", tid) is None:
            return _res("lww_skipped", reason="type deleted")
        if not lww_wins(store, f"type:{tid}:name", ts, writer):
            return _res("lww_skipped", reason="stale type rename")
        with _action(f"Rename type to {p.get('name')!r}") as tx:
            ops.rename_type(store, tid, str(p.get("name") or ""))
            tx.claim_lww(f"type:{tid}:name", "type", tid)
        return _res()

    if op_type == "type.style":
        tid = mapper.resolve("type", p.get("type_id"))
        assert tid is not None
        if store.get("type", tid) is None:
            return _res("lww_skipped", reason="type deleted")
        cur_t = T.get_type(store, tid)
        style = {k: p[k] or None for k in ("icon", "color")
                 if k in p and lww_wins(store, f"type:{tid}:{k}", ts, writer)}
        have = set(T.own_default_tags(store, tid))
        if "add_tags" in p or "remove_tags" in p:
            add = {normalize_tag(t) for t in (p.get("add_tags") or [])}
            remove = {normalize_tag(t) for t in (p.get("remove_tags") or [])}
        else:
            # Legacy clients send a complete replacement list.
            want = {normalize_tag(t) for t in (p["tags"] or [])} if "tags" in p else have
            add, remove = want - have, have - want
        won = {t for t in add | remove if lww_wins(store, f"ttag:{tid}:{t}", ts, writer)}
        if not style and not won:
            if "icon" in p or "color" in p or add or remove:
                return _res("lww_skipped", reason="stale type style")
            return _res()
        with _action("Edit type") as tx:
            for key in style:
                tx.claim_lww(f"type:{tid}:{key}", "type", tid)
            if style:
                ops.set_type_style(store, tid, icon=style.get("icon", cur_t.icon),
                                   color=style.get("color", cur_t.color))
            for tag in won:
                tx.claim_lww(f"ttag:{tid}:{tag}", "type_default_tag", {"type_id": tid, "tag": tag})
            if won:
                ops.set_type_default_tags(store, tid, (have - (remove & won)) | (add & won))
        return _res()

    if op_type == "type.child_type":
        tid = mapper.resolve("type", p.get("type_id"))
        assert tid is not None
        if store.get("type", tid) is None:
            return _res("lww_skipped", reason="type deleted")
        if not lww_wins(store, f"type:{tid}:child_type_id", ts, writer):
            return _res("lww_skipped", reason="stale child_type")
        ctid = mapper.resolve("type", p.get("child_type_id"))
        if ctid is not None and store.get("type", ctid) is None:
            ctid = None
        with _action("Set child type") as tx:
            ops.set_type_child_type(store, tid, ctid)
            tx.claim_lww(f"type:{tid}:child_type_id", "type", tid)
        return _res()

    if op_type == "type.move":
        tid = mapper.resolve("type", p.get("type_id"))
        parent_id = mapper.resolve("type", p.get("parent_id"))
        assert tid is not None and parent_id is not None
        trow = store.get("type", tid)
        if trow is None or store.get("type", parent_id) is None:
            return _res("lww_skipped", reason="type deleted")
        if not lww_wins(store, f"type:{tid}:parent_id", ts, writer):
            return _res("lww_skipped", reason="stale type move")
        pos = int(p["position"]) if p.get("position") is not None else None
        if (pos is not None or trow["parent_id"] == parent_id) and not lww_wins(store, f"type:{tid}:position", ts, writer):
            return _res("lww_skipped", reason="stale type move")
        if pos is not None and "next_id" in p:
            pos = _type_position(parent_id, pos, tid)
        cur = str(p.get("default_currency") or default_currency)
        with _action("Move type"):
            ops.move_type(store, tid, parent_id, pos, default_currency=cur)
        return _res()

    if op_type == "type.shift":
        tid = mapper.resolve("type", p.get("type_id"))
        assert tid is not None
        if store.get("type", tid) is None:
            return _res("lww_skipped", reason="type deleted")
        if not lww_wins(store, f"type:{tid}:position", ts, writer):
            return _res("lww_skipped", reason="stale type shift")
        t = T.get_type(store, tid)
        if t.builtin or t.parent_id is None:
            raise ValidationError("the built-in type cannot be moved")
        sibs = [s.id for s in T.child_types(store, t.parent_id)]
        pos = sibs.index(tid)
        delta = -1 if p.get("direction") == "up" or int(p.get("delta", 0)) < 0 else 1
        if p.get("parent_id") is not None and mapper.resolve("type", p["parent_id"]) != t.parent_id:
            return _res("lww_skipped", reason="type moved since shift")
        new_pos = max(0, min(len(sibs) - 1, pos + _shift_delta("type", sibs, tid, delta)))
        if new_pos != pos:
            with _action("Move type"):
                ops.move_type(store, tid, t.parent_id, new_pos)
        return _res()

    if op_type == "type.delete":
        from treenode.core.store import _TYPE_LWW_COLS

        tid = mapper.resolve("type", p.get("type_id"))
        assert tid is not None
        if store.get("type", tid) is None:
            return _res("lww_skipped", reason="already deleted")
        if not all(lww_wins(store, f"type:{tid}:{col}", ts, writer) for col in _TYPE_LWW_COLS):
            return _res("lww_skipped", reason="stale type delete")
        # Deleting a type also retypes its nodes, drops its fields and default
        # tags and reparents its subtypes: rows other writers may have given
        # it after the delete was made.
        if _lww_newer(store, [
            *(f"node:{r['id']}:type_id" for r in store.read("SELECT id FROM node WHERE type_id = ?", (tid,))),
            *(f"fdef:{r['id']}" for r in store.read(
                "SELECT id FROM field_def WHERE owner_kind = 'type' AND owner_id = ?", (tid,))),
            *(f"type:{r['id']}:parent_id" for r in store.read("SELECT id FROM type WHERE parent_id = ?", (tid,))),
            *(f"type:{r['id']}:child_type_id" for r in store.read(
                "SELECT id FROM type WHERE child_type_id = ? AND id != ?", (tid, tid))),
        ], ts, writer) or _lww_newer_prefixes(store, [f"ttag:{tid}:"], ts, writer):
            return _res("lww_skipped", reason="type gained newer members or fields")
        with _action("Delete type"):
            ops.delete_type(store, tid, reassign=bool(p.get("reassign", True)))
        return _res()

    # ---- Bookmarks & Saved Searches -----------------------------------------
    if op_type == "bookmark.add":
        nid = mapper.resolve("node", p.get("node_id"))
        assert nid is not None
        if store.get("node", nid) is None:
            return _res("lww_skipped", reason="node deleted")
        if p.get("letter") is not None:
            owner = store.scalar("SELECT id FROM bookmark WHERE letter = ?", (p["letter"],))
            if owner is not None and not lww_wins(store, f"bm:{owner}", ts, writer):
                return _res("lww_skipped", reason="newer bookmark owns this shortcut")
        with _action("Set bookmark"):
            bid = ops.set_bookmark(store, nid, letter=p.get("letter"), name=p.get("name"))
            _rec("bookmark", p.get("temp_id"), bid)
        return _res(id=bid)

    if op_type == "bookmark.rename":
        bid = mapper.resolve("bookmark", p.get("bookmark_id"))
        assert bid is not None
        if store.get("bookmark", bid) is None:
            return _res("lww_skipped", reason="bookmark deleted")
        if not lww_wins(store, f"bm:{bid}", ts, writer):
            return _res("lww_skipped", reason="stale bookmark rename")
        with _action("Rename bookmark") as tx:
            ops.rename_bookmark(store, bid, str(p.get("name") or ""))
            tx.claim_lww(f"bm:{bid}", "bookmark", bid)
        return _res()

    if op_type == "bookmark.set_letter":
        bid = mapper.resolve("bookmark", p.get("bookmark_id"))
        assert bid is not None
        row = store.get("bookmark", bid)
        if row is None:
            return _res("lww_skipped", reason="bookmark deleted")
        if not lww_wins(store, f"bm:{bid}", ts, writer):
            return _res("lww_skipped", reason="stale bookmark letter")
        letter = (str(p.get("letter") or "").strip()) or None
        if letter is not None and (len(letter) != 1 or not letter.isalpha() or not letter.isascii()):
            raise ValidationError("bookmark letter must be a single ASCII letter")
        with _action("Set bookmark letter") as tx:
            if letter is not None:
                for other in tx.read("SELECT id FROM bookmark WHERE letter = ? AND id != ?", (letter, bid)):
                    if not lww_wins(store, f"bm:{other['id']}", ts, writer):
                        return _res("lww_skipped", reason="newer bookmark owns this shortcut")
                    tx.update("bookmark", other["id"], {"letter": None})
            tx.claim_lww(f"bm:{bid}", "bookmark", bid)
            tx.update("bookmark", bid, {"letter": letter})
        return _res()

    if op_type == "bookmark.shift":
        bid = mapper.resolve("bookmark", p.get("bookmark_id"))
        assert bid is not None
        if store.get("bookmark", bid) is None:
            return _res("lww_skipped", reason="bookmark deleted")
        if not lww_wins(store, f"bm:{bid}:position", ts, writer):
            return _res("lww_skipped", reason="stale bookmark shift")
        order = [r["id"] for r in store.read("SELECT id FROM bookmark ORDER BY position, id")]
        delta = _shift_delta("bookmark", order, bid, int(p.get("delta", 0)))
        with _action("Reorder bookmark"):
            ops.shift_bookmark(store, bid, delta)
        return _res()

    if op_type == "bookmark.delete":
        bid = mapper.resolve("bookmark", p.get("bookmark_id"))
        assert bid is not None
        if store.get("bookmark", bid) is None:
            return _res("lww_skipped", reason="already deleted")
        if not lww_wins(store, f"bm:{bid}", ts, writer):
            return _res("lww_skipped", reason="stale bookmark delete")
        with _action("Delete bookmark"):
            ops.delete_bookmark(store, bid)
        return _res()

    if op_type == "saved_search.save":
        name = str(p.get("name") or "").strip()
        raw_query = str(p.get("query") or "")
        query = strip_query_prefix(raw_query)
        if not query:
            raise ValidationError("query cannot be empty")
        raw_vm = p.get("view_mode")
        vm = str(raw_vm) if raw_vm is not None else None
        run_query(store, query)
        with _action(f"Save search {name!r}") as tx:
            if skipped := _check_named_save("saved_search", "ss", name):
                return skipped
            existed = tx.scalar("SELECT 1 FROM saved_search WHERE name = ?", (name,)) is not None
            sid = ops.save_search(store, name, raw_query, view_mode=vm)
            tx.claim_lww(f"ss:{sid}", "saved_search", sid)
            return _merged_save("saved_search", sid, existed)

    if op_type == "saved_search.update":
        sid = mapper.resolve("saved_search", p.get("search_id"))
        assert sid is not None
        name = str(p.get("name") or "").strip()
        raw_query = str(p.get("query") or "")
        rename_only = bool(name and p.get("rename_only") is True)
        with _action("Edit saved search") as tx:
            row = store.get("saved_search", sid)
            if row is None:
                return _res("lww_skipped", reason="saved search deleted")
            if not lww_wins(store, f"ss:{sid}", ts, writer):
                return _res("lww_skipped", reason="stale saved search update")
            if _adopted_rename("saved_search", "search_id", row):
                return _res("lww_skipped", reason="merged into an existing saved search")
            if not rename_only:
                query = strip_query_prefix(raw_query)
                if not query:
                    raise ValidationError("query cannot be empty")
                run_query(store, query)
            if name and name != row["name"]:
                ops.rename_search(store, sid, name)
            if not rename_only:
                ops.update_search_query(store, sid, raw_query)
            if "view_mode" in p:
                ops.set_search_view_mode(store, sid, p["view_mode"])
            tx.claim_lww(f"ss:{sid}", "saved_search", sid)
        return _res()

    if op_type == "saved_search.shift":
        sid = mapper.resolve("saved_search", p.get("search_id"))
        assert sid is not None
        if store.get("saved_search", sid) is None:
            return _res("lww_skipped", reason="saved search deleted")
        if not lww_wins(store, f"ss:{sid}:position", ts, writer):
            return _res("lww_skipped", reason="stale saved search shift")
        order = [r["id"] for r in store.read("SELECT id FROM saved_search ORDER BY position, id")]
        delta = _shift_delta("saved_search", order, sid, int(p.get("delta", 0)))
        with _action("Reorder saved search"):
            ops.shift_search(store, sid, delta)
        return _res()

    if op_type == "saved_search.pin":
        sid = mapper.resolve("saved_search", p.get("search_id"))
        assert sid is not None
        if store.get("saved_search", sid) is None:
            return _res("lww_skipped", reason="saved search deleted")
        if not lww_wins(store, f"ss:{sid}", ts, writer):
            return _res("lww_skipped", reason="stale saved search pin")
        pinned = bool(p.get("pinned"))
        with _action(f"{'Pin' if pinned else 'Unpin'} saved search") as tx:
            ops.set_search_pinned(store, sid, pinned)
            tx.claim_lww(f"ss:{sid}", "saved_search", sid)
        return _res()

    if op_type == "saved_search.view_mode":
        sid = mapper.resolve("saved_search", p.get("search_id"))
        assert sid is not None
        if store.get("saved_search", sid) is None:
            return _res("lww_skipped", reason="saved search deleted")
        if not lww_wins(store, f"ss:{sid}", ts, writer):
            return _res("lww_skipped", reason="stale saved search view_mode")
        raw_vm = p.get("view_mode")
        if not isinstance(raw_vm, str):
            raise ValidationError("saved search view_mode must be 'list' or 'tree'")
        with _action(f"Set saved search view to {raw_vm}") as tx:
            ops.set_search_view_mode(store, sid, raw_vm)
            tx.claim_lww(f"ss:{sid}", "saved_search", sid)
        return _res()

    if op_type == "saved_search.delete":
        if _adopted("saved_search", "search_id"):
            return _res("lww_skipped", reason="merged into an existing saved search")
        sid = mapper.resolve("saved_search", p.get("search_id"))
        assert sid is not None
        if store.get("saved_search", sid) is None:
            return _res("lww_skipped", reason="already deleted")
        if not lww_wins(store, f"ss:{sid}", ts, writer):
            return _res("lww_skipped", reason="stale saved search delete")
        with _action("Delete saved search"):
            ops.delete_search(store, sid)
        return _res()

    # ---- Voice readouts -----------------------------------------------------
    if op_type == "voice_readout.save":
        name = str(p.get("name") or "").strip()
        query = str(p.get("query") or "").strip()
        raw_mw = p.get("max_words", 10)
        if isinstance(raw_mw, bool) or not isinstance(raw_mw, int):
            try:
                mw = int(raw_mw)
            except (TypeError, ValueError):
                raise ValidationError("max_words must be a non-negative integer") from None
        else:
            mw = raw_mw
        skip_tags = bool(p.get("skip_tags", False))
        with _action(f"Save voice readout {name!r}") as tx:
            if skipped := _check_named_save("voice_readout", "vr", name):
                return skipped
            existed = tx.scalar(
                "SELECT 1 FROM voice_readout WHERE name = ? COLLATE NOCASE", (name,)) is not None
            vid = ops.save_voice_readout(store, name, query, mw, skip_tags=skip_tags)
            tx.claim_lww(f"vr:{vid}", "voice_readout", vid)
            return _merged_save("voice_readout", vid, existed)

    if op_type == "voice_readout.update":
        vid = mapper.resolve("voice_readout", p.get("readout_id"))
        assert vid is not None
        name = str(p["name"]).strip() if p.get("name") is not None else None
        query = str(p["query"]).strip() if p.get("query") is not None else None
        mw: int | None = None
        if p.get("max_words") is not None:
            raw_mw = p["max_words"]
            if isinstance(raw_mw, bool):
                raise ValidationError("max_words must be a non-negative integer")
            try:
                mw = int(raw_mw)
            except (TypeError, ValueError):
                raise ValidationError("max_words must be a non-negative integer") from None
        skip_tags = bool(p["skip_tags"]) if p.get("skip_tags") is not None else None
        with _action("Edit voice readout") as tx:
            row = store.get("voice_readout", vid)
            if row is None:
                return _res("lww_skipped", reason="voice readout deleted")
            if not lww_wins(store, f"vr:{vid}", ts, writer):
                return _res("lww_skipped", reason="stale voice readout update")
            if _adopted_rename("voice_readout", "readout_id", row):
                return _res("lww_skipped", reason="merged into an existing voice readout")
            ops.update_voice_readout(store, vid, name=name, query=query, max_words=mw, skip_tags=skip_tags)
            tx.claim_lww(f"vr:{vid}", "voice_readout", vid)
        return _res()

    if op_type == "voice_readout.shift":
        vid = mapper.resolve("voice_readout", p.get("readout_id"))
        assert vid is not None
        if store.get("voice_readout", vid) is None:
            return _res("lww_skipped", reason="voice readout deleted")
        if not lww_wins(store, f"vr:{vid}:position", ts, writer):
            return _res("lww_skipped", reason="stale voice readout shift")
        order = [r["id"] for r in store.read("SELECT id FROM voice_readout ORDER BY position, id")]
        delta = _shift_delta("voice_readout", order, vid, int(p.get("delta", 0)))
        with _action("Reorder voice readout"):
            ops.shift_voice_readout(store, vid, delta)
        return _res()

    if op_type == "voice_readout.pin":
        vid = mapper.resolve("voice_readout", p.get("readout_id"))
        assert vid is not None
        if store.get("voice_readout", vid) is None:
            return _res("lww_skipped", reason="voice readout deleted")
        if not lww_wins(store, f"vr:{vid}", ts, writer):
            return _res("lww_skipped", reason="stale voice readout pin")
        pinned = bool(p.get("pinned"))
        with _action(f"{'Pin' if pinned else 'Unpin'} voice readout") as tx:
            ops.set_voice_readout_pinned(store, vid, pinned)
            tx.claim_lww(f"vr:{vid}", "voice_readout", vid)
        return _res()

    if op_type == "voice_readout.delete":
        if _adopted("voice_readout", "readout_id"):
            return _res("lww_skipped", reason="merged into an existing voice readout")
        vid = mapper.resolve("voice_readout", p.get("readout_id"))
        assert vid is not None
        if store.get("voice_readout", vid) is None:
            return _res("lww_skipped", reason="already deleted")
        if not lww_wins(store, f"vr:{vid}", ts, writer):
            return _res("lww_skipped", reason="stale voice readout delete")
        with _action("Delete voice readout"):
            ops.delete_voice_readout(store, vid)
        return _res()

    # ---- Context / Batch Planner -------------------------------------------
    if op_type == "planner_profile.create":
        name = str(p.get("name") or "").strip()
        if not name:
            raise ValidationError("profile name cannot be empty")
        existing = store.read_one(
            "SELECT id FROM planner_profile WHERE name = ? COLLATE NOCASE", (name,)
        )
        temp_id = p.get("temp_id")
        with _action(f"Create planner profile {name!r}"):
            if existing is not None:
                pid = int(existing["id"])
                _adopt("planner_profile", temp_id, pid)
            else:
                pid = ops.create_planner_profile(store, name)
            if _is_temp_id(temp_id):
                _rec("planner_profile", temp_id, pid)
        return _res(id=pid, merged=existing is not None)

    if op_type == "planner_profile.rename":
        if _adopted("planner_profile", "profile_id"):
            return _res("lww_skipped", reason="merged into an existing planner profile")
        pid = mapper.resolve("planner_profile", p.get("profile_id"))
        assert pid is not None
        if store.get("planner_profile", pid) is None:
            return _res("lww_skipped", reason="planner profile deleted")
        if not lww_wins(store, f"pp:{pid}", ts, writer):
            return _res("lww_skipped", reason="stale planner profile rename")
        name = str(p.get("name") or "").strip()
        with _action(f"Rename planner profile to {name!r}") as tx:
            ops.rename_planner_profile(store, pid, name)
            tx.claim_lww(f"pp:{pid}", "planner_profile", pid)
        return _res()

    if op_type == "planner_profile.delete":
        if _adopted("planner_profile", "profile_id"):
            return _res("lww_skipped", reason="merged into an existing planner profile")
        pid = mapper.resolve("planner_profile", p.get("profile_id"))
        assert pid is not None
        if store.get("planner_profile", pid) is None:
            return _res("lww_skipped", reason="already deleted")
        if not lww_wins(store, f"pp:{pid}", ts, writer):
            return _res("lww_skipped", reason="stale planner profile delete")
        # The delete also drops the profile's contexts and saved planner state.
        from treenode.core.planner import planner_state_key

        state_keys = [planner_state_key(k, pid) for k in ("config", "session")]
        if pid == 1:
            state_keys += ["config", "session"]
        if _lww_newer(store, [
            *(f"pc:{r['id']}" for r in store.read("SELECT id FROM planner_context WHERE profile_id = ?", (pid,))),
            *(f"ps:{k}" for k in state_keys),
        ], ts, writer):
            return _res("lww_skipped", reason="planner profile changed since delete")
        with _action("Delete planner profile"):
            ops.delete_planner_profile(store, pid)
        return _res()

    if op_type == "planner_context.save":
        pid = mapper.resolve("planner_profile", p.get("profile_id", 1))
        assert pid is not None
        if store.get("planner_profile", pid) is None:
            return _res("lww_skipped", reason="planner profile deleted")
        name = str(p.get("name") or "").strip()
        if not name:
            raise ValidationError("context name cannot be empty")
        tags = p.get("tags", [])
        cost = p.get("cost", 1.0)
        pinned = bool(p.get("pinned", False))
        with _action(f"Save planner context {name!r}") as tx:
            if skipped := _check_named_save("planner_context", "pc", name, pid):
                return skipped
            existed = tx.scalar(
                "SELECT 1 FROM planner_context WHERE profile_id = ? AND name = ? COLLATE NOCASE",
                (pid, name)) is not None
            cid = ops.save_planner_context(store, name, tags, cost, pinned=pinned, profile_id=pid)
            tx.claim_lww(f"pc:{cid}", "planner_context", cid)
            return _merged_save("planner_context", cid, existed)

    if op_type == "planner_context.update":
        cid = mapper.resolve("planner_context", p.get("context_id"))
        assert cid is not None
        name = str(p["name"]).strip() if p.get("name") is not None else None
        tags = p["tags"] if "tags" in p and p["tags"] is not None else None
        cost = p["cost"] if "cost" in p and p["cost"] is not None else None
        pinned = bool(p["pinned"]) if "pinned" in p and p["pinned"] is not None else None
        with _action("Edit planner context") as tx:
            row = store.get("planner_context", cid)
            if row is None:
                return _res("lww_skipped", reason="planner context deleted")
            if not lww_wins(store, f"pc:{cid}", ts, writer):
                return _res("lww_skipped", reason="stale planner context update")
            if _adopted_rename("planner_context", "context_id", row):
                return _res("lww_skipped", reason="merged into an existing planner context")
            ops.update_planner_context(store, cid, name=name, tags=tags, cost=cost, pinned=pinned)
            tx.claim_lww(f"pc:{cid}", "planner_context", cid)
        return _res()

    if op_type == "planner_context.shift":
        cid = mapper.resolve("planner_context", p.get("context_id"))
        assert cid is not None
        if store.get("planner_context", cid) is None:
            return _res("lww_skipped", reason="planner context deleted")
        if not lww_wins(store, f"pc:{cid}:position", ts, writer):
            return _res("lww_skipped", reason="stale planner context shift")
        order = [r["id"] for r in store.read(
            "SELECT id FROM planner_context WHERE profile_id = ? ORDER BY position, id",
            (store.get("planner_context", cid)["profile_id"],))]
        delta = _shift_delta("planner_context", order, cid, int(p.get("delta", 0)))
        with _action("Reorder planner context"):
            ops.shift_planner_context(store, cid, delta)
        return _res()

    if op_type == "planner_context.pin":
        cid = mapper.resolve("planner_context", p.get("context_id"))
        assert cid is not None
        if store.get("planner_context", cid) is None:
            return _res("lww_skipped", reason="planner context deleted")
        if not lww_wins(store, f"pc:{cid}", ts, writer):
            return _res("lww_skipped", reason="stale planner context pin")
        pinned = bool(p.get("pinned"))
        with _action(f"{'Pin' if pinned else 'Unpin'} planner context") as tx:
            ops.set_planner_context_pinned(store, cid, pinned)
            tx.claim_lww(f"pc:{cid}", "planner_context", cid)
        return _res()

    if op_type == "planner_context.delete":
        if _adopted("planner_context", "context_id"):
            return _res("lww_skipped", reason="merged into an existing planner context")
        cid = mapper.resolve("planner_context", p.get("context_id"))
        assert cid is not None
        if store.get("planner_context", cid) is None:
            return _res("lww_skipped", reason="already deleted")
        if not lww_wins(store, f"pc:{cid}", ts, writer):
            return _res("lww_skipped", reason="stale planner context delete")
        with _action("Delete planner context"):
            ops.delete_planner_context(store, cid)
        return _res()

    if op_type == "planner_state.set_config":
        from treenode.core.planner import planner_state_key

        pid = mapper.resolve("planner_profile", p.get("profile_id", 1))
        assert pid is not None
        if store.get("planner_profile", pid) is None:
            return _res("lww_skipped", reason="planner profile deleted")
        skey = planner_state_key("config", pid)
        if not lww_wins(store, f"ps:{skey}", ts, writer):
            return _res("lww_skipped", reason="stale planner config update")
        cfg = p.get("config")
        if not isinstance(cfg, dict):
            raise ValidationError("planner config must be an object")
        with _action("Update planner settings") as tx:
            ops.set_planner_config(store, cfg, profile_id=pid)
            tx.claim_lww(f"ps:{skey}", "planner_state", {"key": skey})
        return _res()

    if op_type == "planner_state.set_session":
        from treenode.core.planner import (
            planner_state_key,
            remap_planner_session_dict,
            strip_temp_planner_session_dict,
        )

        pid = mapper.resolve("planner_profile", p.get("profile_id", 1))
        assert pid is not None
        if store.get("planner_profile", pid) is None:
            return _res("lww_skipped", reason="planner profile deleted")
        skey = planner_state_key("session", pid)
        if not lww_wins(store, f"ps:{skey}", ts, writer):
            return _res("lww_skipped", reason="stale planner session update")
        sess = p.get("session")
        if not isinstance(sess, dict):
            raise ValidationError("planner session must be an object")
        nmap = {int(k): v for k, v in mapper.maps.get("node", {}).items()}
        cmap = {int(k): v for k, v in mapper.maps.get("planner_context", {}).items()}
        remapped = strip_temp_planner_session_dict(remap_planner_session_dict(sess, nmap, cmap))
        with _action("Update planner session") as tx:
            ops.set_planner_session(store, remapped, profile_id=pid)
            tx.claim_lww(f"ps:{skey}", "planner_state", {"key": skey})
        return _res()

    # ---- Tags ---------------------------------------------------------------
    if op_type == "tag.rename":
        old = str(p.get("old") or "")
        new = str(p.get("new") or "")
        inc = bool(p.get("include_nested", True))
        stale: list[str] = []

        def _wins(key: str) -> bool:
            # Tags added or text edited after an offline rename stay as written.
            if lww_wins(store, key, ts, writer):
                return True
            stale.append(key)
            return False

        with _action(f"Rename #{old} to #{new}"):
            n = tagops.rename_tag(store, old, new, include_nested=inc, wins=_wins)
        if n == 0 and stale:
            return _res("lww_skipped", reason="tag changed since rename")
        return _res(changed=n)

    # ---- Versioning (Branches & Snapshots) ----------------------------------
    if op_type == "branch.create":
        nid = mapper.resolve("node", p.get("node_id"))
        assert nid is not None
        if not store.index.is_live(nid):
            return _res("lww_skipped", reason="node not live")
        from_snap = mapper.resolve("node_snapshot", p.get("from_snapshot_id"))
        name = str(p.get("name") or "").strip()
        switch = bool(p.get("switch", True))
        cur = str(p.get("default_currency") or default_currency)
        with _action(f"Create branch {name!r}"):
            bid = V.create_branch(
                store, nid, name, from_snapshot_id=from_snap, switch=switch, default_currency=cur,
            )
            _rec("node_branch", p.get("temp_id"), bid)
            if p.get("temp_main_id") is not None:
                main_br = store.read_one(
                    "SELECT id FROM node_branch WHERE node_id = ? AND name = ? COLLATE NOCASE",
                    (nid, V.MAIN_BRANCH),
                )
                if main_br is not None:
                    _rec("node_branch", p.get("temp_main_id"), main_br["id"])
            if from_snap is None and p.get("temp_base_snapshot_id") is not None:
                br_row = store.get("node_branch", bid)
                if br_row is not None and br_row["base_snapshot_id"] is not None:
                    _rec("node_snapshot", p.get("temp_base_snapshot_id"), br_row["base_snapshot_id"])
        return _res(id=bid)

    if op_type == "branch.switch":
        nid = mapper.resolve("node", p.get("node_id"))
        bid = mapper.resolve("node_branch", p.get("branch_id"))
        assert nid is not None and bid is not None
        if not store.index.is_live(nid) or store.get("node_branch", bid) is None:
            return _res("lww_skipped", reason="node or branch missing")
        if not _branches_win(nid):
            return _res("lww_skipped", reason="branches changed since switch")
        with _action("Switch branch") as tx:
            bname = V.switch_branch(store, nid, bid)
            tx.claim_lww(f"br:{bid}", "node_branch", bid)
        return _res(branch_name=bname)

    if op_type == "branch.rename":
        bid = mapper.resolve("node_branch", p.get("branch_id"))
        assert bid is not None
        if store.get("node_branch", bid) is None:
            return _res("lww_skipped", reason="branch missing")
        if not lww_wins(store, f"br:{bid}", ts, writer):
            return _res("lww_skipped", reason="stale branch rename")
        name = str(p.get("name") or "").strip()
        with _action(f"Rename branch to {name!r}") as tx:
            V.rename_branch(store, bid, name)
            tx.claim_lww(f"br:{bid}", "node_branch", bid)
        return _res()

    if op_type == "branch.promote":
        bid = mapper.resolve("node_branch", p.get("branch_id"))
        assert bid is not None
        brow = store.get("node_branch", bid)
        if brow is None:
            return _res("lww_skipped", reason="branch missing")
        if not _branches_win(brow["node_id"]):
            return _res("lww_skipped", reason="branches changed since promote")
        with _action("Promote branch to main"):
            snap_id = V.promote_branch(store, bid)
            _rec("node_snapshot", p.get("temp_snapshot_id"), snap_id)
        return _res(snapshot_id=snap_id)

    if op_type == "branch.fork":
        bid = mapper.resolve("node_branch", p.get("branch_id"))
        assert bid is not None
        if store.get("node_branch", bid) is None:
            return _res("lww_skipped", reason="branch missing")
        cur = str(p.get("default_currency") or default_currency)
        with _action("Fork branch to sibling") as tx:
            start = len(tx.ops)
            new_id = V.fork_branch_to_sibling(store, bid, name=p.get("name"), default_currency=cur)
            _rec("node", p.get("temp_id"), new_id)
            fork_digest = p.get("fork_digest")
            digest_ok = fork_digest is None or import_inventory(tx, start)[1] == fork_digest
            all_nodes = [o["row"]["id"] for o in tx.ops[start:] if o["op"] == "i" and o["t"] == "node"]
            all_defs = [o["row"]["id"] for o in tx.ops[start:] if o["op"] == "i" and o["t"] == "field_def"]
            temp_nodes = p.get("temp_node_ids")
            if digest_ok and isinstance(temp_nodes, list) and len(temp_nodes) == len(all_nodes):
                for t_id, s_id in zip(temp_nodes, all_nodes):
                    _rec("node", t_id, s_id)
            temp_defs = p.get("temp_def_ids")
            if digest_ok and isinstance(temp_defs, list) and len(temp_defs) == len(all_defs):
                for t_id, s_id in zip(temp_defs, all_defs):
                    _rec("field_def", t_id, s_id)
        return _res(id=new_id)

    if op_type == "branch.delete":
        bid = mapper.resolve("node_branch", p.get("branch_id"))
        assert bid is not None
        if store.get("node_branch", bid) is None:
            return _res("lww_skipped", reason="already deleted")
        if not lww_wins(store, f"br:{bid}", ts, writer):
            return _res("lww_skipped", reason="stale branch delete")
        with _action("Delete branch"):
            V.delete_branch(store, bid)
        return _res()

    if op_type == "node_snapshot.create":
        nid = mapper.resolve("node", p.get("node_id"))
        assert nid is not None
        if not store.index.is_live(nid):
            return _res("lww_skipped", reason="node not live")
        label = str(p.get("label") or "")
        with _action(f"Snapshot {label!r}"):
            sid = V.create_node_snapshot(store, nid, label)
            _rec("node_snapshot", p.get("temp_id"), sid)
        return _res(id=sid)

    if op_type == "node_snapshot.restore":
        sid = mapper.resolve("node_snapshot", p.get("snapshot_id"))
        assert sid is not None
        if store.get("node_snapshot", sid) is None:
            return _res("lww_skipped", reason="snapshot missing")
        mode = str(p.get("mode") or "inplace").strip()
        if mode != "copy":
            # In place (or onto a new branch) replaces the node's subtree:
            # never over edits made there after the restore.
            snap_node = store.get("node_snapshot", sid)["node_id"]
            if store.get("node", snap_node) is not None and _lww_newer_prefixes(store, [
                f"{kind}:{nid}:"
                for nid in [snap_node, *store.index.descendants(snap_node)]
                for kind in ("node", "fv", "ntag")
            ], ts, writer):
                return _res("lww_skipped", reason="node changed since restore")
        bname = p.get("branch_name")
        cname = p.get("copy_name")
        cur = str(p.get("default_currency") or default_currency)
        with _action("Restore snapshot") as tx:
            start = len(tx.ops)
            res_id = V.restore_node_snapshot(
                store, sid, mode=mode, branch_name=bname, copy_name=cname, default_currency=cur,
            )
            if mode == "branch":
                _rec("node_branch", p.get("temp_id"), res_id)
                if p.get("temp_main_id") is not None:
                    srow = store.get("node_snapshot", sid)
                    if srow is not None:
                        main_br = store.read_one(
                            "SELECT id FROM node_branch WHERE node_id = ? AND name = ? COLLATE NOCASE",
                            (srow["node_id"], V.MAIN_BRANCH),
                        )
                        if main_br is not None:
                            _rec("node_branch", p.get("temp_main_id"), main_br["id"])
            elif mode == "copy":
                _rec("node", p.get("temp_id"), res_id)
                all_nodes = [o["row"]["id"] for o in tx.ops[start:] if o["op"] == "i" and o["t"] == "node"]
                all_defs = [o["row"]["id"] for o in tx.ops[start:] if o["op"] == "i" and o["t"] == "field_def"]
                temp_nodes = p.get("temp_node_ids")
                if isinstance(temp_nodes, list) and len(temp_nodes) == len(all_nodes):
                    for t_id, s_id in zip(temp_nodes, all_nodes):
                        _rec("node", t_id, s_id)
                temp_defs = p.get("temp_def_ids")
                if isinstance(temp_defs, list) and len(temp_defs) == len(all_defs):
                    for t_id, s_id in zip(temp_defs, all_defs):
                        _rec("field_def", t_id, s_id)
        return _res(id=res_id)

    if op_type == "node_snapshot.delete":
        sid = mapper.resolve("node_snapshot", p.get("snapshot_id"))
        assert sid is not None
        if store.get("node_snapshot", sid) is None:
            return _res("lww_skipped", reason="already deleted")
        with _action("Delete snapshot"):
            V.delete_node_snapshot(store, sid)
        return _res()

    if op_type == "db_snapshot.create":
        label = str(p.get("label") or "")
        sid = V.create_db_snapshot(store, label, ts=ts)
        _rec("db_snapshot", p.get("temp_id"), sid)
        return _res(id=sid)

    if op_type == "db_snapshot.restore":
        sid = mapper.resolve("db_snapshot", p.get("snapshot_id"))
        assert sid is not None
        if store.read_one("SELECT 1 FROM db_snapshot WHERE id = ?", (sid,)) is None:
            return _res("lww_skipped", reason="DB snapshot missing")
        # Restoring replaces everything: a stale restore would silently
        # discard all edits other writers made after it.
        if store.scalar(
            "SELECT 1 FROM sync_lww WHERE ts > ? OR (ts = ? AND writer > ?) LIMIT 1", (ts, ts, writer),
        ) is not None:
            return _res("lww_skipped", reason="database changed since restore")
        auto_snap = bool(p.get("auto_snapshot", True))
        safety_id = V.restore_db_snapshot(store, sid, auto_snapshot=auto_snap, ts=ts)
        if safety_id is not None:
            _rec("db_snapshot", p.get("temp_safety_id"), safety_id)
        return _res(safety_snapshot_id=safety_id)

    if op_type == "db_snapshot.delete":
        sid = mapper.resolve("db_snapshot", p.get("snapshot_id"))
        assert sid is not None
        if store.read_one("SELECT 1 FROM db_snapshot WHERE id = ?", (sid,)) is None:
            return _res("lww_skipped", reason="already deleted")
        V.delete_db_snapshot(store, sid)
        return _res()

    # ---- Undo / Redo --------------------------------------------------------
    if op_type == "undo":
        label = store.undo()
        return _res(label=label)

    if op_type == "redo":
        label = store.redo()
        return _res(label=label)

    if op_type == "undo_to":
        gid = int(p.get("group_id", 0))
        steps = store.undo_to(gid)
        return _res(steps=steps)

    if op_type == "undo.clear":
        store.clear_undo()
        return _res()

    # ---- Row-level Replay (Desktop Replica Undo/Redo & Compound Ops) --------
    if op_type == "tx.replay":
        raw_ops = p.get("ops")
        if not isinstance(raw_ops, list):
            raise ValidationError("tx.replay requires ops list")
        # Undo may have been queued while the create receipt was in flight
        # or lost. Identical row contents do not prove we created that row.
        for op in raw_ops:
            table, uid = replay_target(op)
            if uid in mapper.maps.get(f"{table}:adopted", {}):
                return _res("lww_skipped", reason="cannot replay edits on a merged row")
        reverse = bool(p.get("reverse", False))
        label = str(p.get("label") or ("Undo" if reverse else "Redo"))
        remapped = _remap_replay_ops(store, mapper, raw_ops)
        if not _replay_lww_ok(store, remapped, reverse, ts, writer):
            return _res("lww_skipped", reason="superseded by a newer change on server")
        try:
            store.apply_remote_replay(
                label, remapped, reverse=reverse, ts=ts, writer=writer, client_id=client_id
            )
        except ConflictError as e:
            return _res("lww_skipped", reason=str(e))
        return _res()

    raise ValidationError(f"unknown sync op type: {op_type!r}")


def _remap_replay_dict(
    store: Store, mapper: _IdMapper, table: str, d: dict[str, Any], def_kinds: dict[int, str]
) -> dict[str, Any]:
    out = dict(d)
    nmap = mapper.node_map()
    if table == "type":
        for col in ("id", "parent_id", "child_type_id"):
            if col in out and out[col] is not None:
                out[col] = mapper.resolve("type", out[col])
    elif table == "type_default_tag":
        if "type_id" in out and out["type_id"] is not None:
            out["type_id"] = mapper.resolve("type", out["type_id"])
    elif table == "node":
        for col in ("id", "parent_id", "orig_parent_id"):
            if col in out and out[col] is not None:
                out[col] = mapper.resolve("node", out[col])
        if "type_id" in out and out["type_id"] is not None:
            out["type_id"] = mapper.resolve("type", out["type_id"])
        if "branch_id" in out and out["branch_id"] is not None:
            out["branch_id"] = mapper.resolve("node_branch", out["branch_id"])
        if isinstance(out.get("notes"), str) and nmap:
            out["notes"] = remap_wikilinks_text(out["notes"], nmap)
    elif table == "node_tag":
        if "node_id" in out and out["node_id"] is not None:
            out["node_id"] = mapper.resolve("node", out["node_id"])
    elif table == "field_def":
        for col in ("id", "overrides_def_id"):
            if col in out and out[col] is not None:
                out[col] = mapper.resolve("field_def", out[col])
        if isinstance(out.get("default_value"), str):
            did = out["id"]
            fkind = out.get("kind") or def_kinds.get(did) or (store.get("field_def", did) or {}).get("kind")
            out["default_value"] = remap_field_default(fkind, out["default_value"], nmap, require_mapped=True)
        if "owner_id" in out and out["owner_id"] is not None:
            kind = out.get("owner_kind")
            if kind is None and "id" in out:
                cur = store.get("field_def", out["id"])
                kind = cur["owner_kind"] if cur is not None else "node"
            out["owner_id"] = mapper.resolve("type" if kind == "type" else "node", out["owner_id"])
    elif table == "field_value":
        if "node_id" in out and out["node_id"] is not None:
            out["node_id"] = mapper.resolve("node", out["node_id"])
        if "field_def_id" in out and out["field_def_id"] is not None:
            out["field_def_id"] = mapper.resolve("field_def", out["field_def_id"])
        did = out.get("field_def_id")
        fkind = def_kinds.get(did) if isinstance(did, int) else None
        if fkind is None and isinstance(did, int):
            r = store.get("field_def", did)
            if r is not None:
                fkind = r["kind"]
                def_kinds[did] = fkind
        if fkind == "node_link" and isinstance(out.get("value_text"), str) and out.get("value_num", True) is not None and nmap:
            mapped = nmap.get(out["value_text"])
            if mapped is not None:
                out["value_text"] = str(mapped)
                out["value_num"] = mapped
        elif fkind == "text" and isinstance(out.get("value_text"), str) and nmap:
            out["value_text"] = remap_wikilinks_text(out["value_text"], nmap)
    elif table == "bookmark":
        if "id" in out and out["id"] is not None:
            out["id"] = mapper.resolve("bookmark", out["id"])
        if "node_id" in out and out["node_id"] is not None:
            out["node_id"] = mapper.resolve("node", out["node_id"])
    elif table == "saved_search":
        if "id" in out and out["id"] is not None:
            out["id"] = mapper.resolve("saved_search", out["id"])
    elif table == "voice_readout":
        if "id" in out and out["id"] is not None:
            out["id"] = mapper.resolve("voice_readout", out["id"])
    elif table in ("planner_profile", "planner_context"):
        if "id" in out:
            out["id"] = mapper.resolve(table, out["id"])
        if "profile_id" in out:
            out["profile_id"] = mapper.resolve("planner_profile", out["profile_id"])
    elif table == "planner_state" and "key" in out:
        from treenode.core.planner import (
            _STATE_KEY_RE,
            remap_planner_session_dict,
            remap_planner_state_key,
            strip_temp_planner_session_dict,
        )

        m = _STATE_KEY_RE.match(str(out["key"]))
        if m:
            resolved_pid = mapper.resolve("planner_profile", int(m.group(2)))
            key = f"{m.group(1)}:{resolved_pid}"
        else:
            key = remap_planner_state_key(out["key"], {int(k): v for k, v in mapper.maps.get("planner_profile", {}).items()})
        out["key"] = key
        if (key == "session" or key.startswith("session:")) and "value_json" in out:
            session = strip_temp_planner_session_dict(
                remap_planner_session_dict(
                    json.loads(out["value_json"]), {int(k): v for k, v in nmap.items()},
                    {int(k): v for k, v in mapper.maps.get("planner_context", {}).items()},
                )
            )
            out["value_json"] = json.dumps(session, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    elif table == "node_branch":
        if "id" in out and out["id"] is not None:
            out["id"] = mapper.resolve("node_branch", out["id"])
        for col in ("node_id", "stash_node_id"):
            if col in out and out[col] is not None:
                out[col] = mapper.resolve("node", out[col])
        if "base_snapshot_id" in out and out["base_snapshot_id"] is not None:
            out["base_snapshot_id"] = mapper.resolve("node_snapshot", out["base_snapshot_id"])
    elif table == "node_snapshot":
        if "id" in out and out["id"] is not None:
            out["id"] = mapper.resolve("node_snapshot", out["id"])
        if "node_id" in out and out["node_id"] is not None:
            out["node_id"] = mapper.resolve("node", out["node_id"])
        if isinstance(out.get("payload"), str) and (nmap or mapper.maps.get("type")):
            out["payload"] = remap_snapshot_payload(out["payload"], nmap, mapper.maps.get("type"))
    return out


def _remap_replay_ops(store: Store, mapper: _IdMapper, raw_ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def_kinds: dict[int, str] = {}
    for op in raw_ops:
        if op.get("t") == "field_def" and isinstance(op.get("row"), dict):
            row = op["row"]
            if "id" in row and "kind" in row:
                try:
                    rid = mapper.resolve("field_def", row["id"])
                    if rid is not None:
                        def_kinds[rid] = row["kind"]
                except NotFoundError:
                    pass
    out: list[dict[str, Any]] = []
    for op in raw_ops:
        t = str(op.get("t") or "")
        kind = str(op.get("op") or "")
        if kind == "u":
            pk = _remap_replay_dict(store, mapper, t, op["pk"], def_kinds)
            update = {"t": t, "op": "u", "pk": pk}
            for side in ("old", "new"):
                mapped = _remap_replay_dict(store, mapper, t, op["pk"] | op[side], def_kinds)
                update[side] = {k: mapped[k] for k in op[side]}
            out.append(update)
        else:
            row = _remap_replay_dict(store, mapper, t, op["row"], def_kinds)
            out.append({"t": t, "op": kind, "row": row})
    return out


def _replay_lww_ok(
    store: Store, ops_list: list[dict[str, Any]], reverse: bool, ts: str, writer: str
) -> bool:
    """Verify every LWW key touched by `tx.replay` wins against current server state."""
    from treenode.core.store import _NODE_LWW_COLS, _TYPE_LWW_COLS

    keys: set[str] = set()
    pos_keys: set[str] = set()
    for op in ops_list:
        t, kind = op["t"], op["op"]
        if t in LIST_LWW_PREFIXES and position_only(op):
            keys.add(f"{LIST_LWW_PREFIXES[t]}:{op['pk']['id']}:position")
        elif t == "node":
            if kind == "u":
                nid = op["pk"]["id"]
                cols = op["old"] if reverse else op["new"]
                if cols.get("deleted_at") is not None and nid in store.index:
                    # Trashes the whole subtree again, like node.trash: not
                    # with nodes another writer put there since.
                    keys.update(f"node:{d}:parent_id" for d in store.index.descendants(nid))
                for col in _NODE_LWW_COLS:
                    if col in cols:
                        if col == "position":
                            pos_keys.add(f"node:{nid}:position")
                        else:
                            keys.add(f"node:{nid}:{col}")
            else:
                nid = op["row"]["id"]
                keys.add(f"node:{nid}:purged")
                for col in _NODE_LWW_COLS:
                    if col != "position":
                        keys.add(f"node:{nid}:{col}")
        elif t == "field_value":
            d = op["pk"] if kind == "u" else op["row"]
            keys.add(f"fv:{d['node_id']}:{d['field_def_id']}")
        elif t == "node_tag":
            d = op["pk"] if kind == "u" else op["row"]
            if d.get("source") == "manual":
                keys.add(f"ntag:{d['node_id']}:{d['tag']}")
        elif t == "type":
            if kind == "u":
                tid = op["pk"]["id"]
                cols = op["old"] if reverse else op["new"]
                for col in _TYPE_LWW_COLS:
                    if col in cols:
                        if col == "position":
                            pos_keys.add(f"type:{tid}:position")
                        else:
                            keys.add(f"type:{tid}:{col}")
            else:
                tid = op["row"]["id"]
                keys.add(f"type:{tid}:purged")
                for col in _TYPE_LWW_COLS:
                    if col != "position":
                        keys.add(f"type:{tid}:{col}")
        elif t == "type_default_tag":
            d = op["pk"] if kind == "u" else op["row"]
            keys.add(f"ttag:{d['type_id']}:{d['tag']}")
        elif t == "field_def":
            did = op["pk"]["id"] if kind == "u" else op["row"]["id"]
            keys.add(f"fdef:{did}")
        elif t == "bookmark":
            bid = op["pk"]["id"] if kind == "u" else op["row"]["id"]
            keys.add(f"bm:{bid}")
        elif t == "saved_search":
            sid = op["pk"]["id"] if kind == "u" else op["row"]["id"]
            keys.add(f"ss:{sid}")
        elif t == "voice_readout":
            vid = op["pk"]["id"] if kind == "u" else op["row"]["id"]
            keys.add(f"vr:{vid}")
        elif t in ("planner_profile", "planner_context", "planner_state"):
            d = op["pk"] if kind == "u" else op["row"]
            prefix = {"planner_profile": "pp", "planner_context": "pc", "planner_state": "ps"}[t]
            keys.add(f"{prefix}:{d['key'] if t == 'planner_state' else d['id']}")
        elif t == "node_branch":
            keys.add(f"br:{op['pk']['id'] if kind == 'u' else op['row']['id']}")
    check = keys if keys else pos_keys
    return all(lww_wins(store, k, ts, writer) for k in check)


def _resolve_field_value_input(
    store: Store, mapper: _IdMapper, kind: Kind, raw_val: Any
) -> Any:
    """Resolve temp IDs / wikilinks / node refs inside a field value input."""
    if kind is Kind.NODE_LINK:
        if isinstance(raw_val, int):
            return mapper.resolve("node", raw_val)
        text = str(raw_val).strip()
        if text.startswith("#"):
            num = text[1:]
            if num.lstrip("-").isdigit():
                return mapper.resolve("node", int(num))
        if text.lstrip("-").isdigit():
            return mapper.resolve("node", int(text))
        hits = resolve_node_ref(store, text)
        if len(hits) != 1:
            raise ValidationError(
                f"{'no' if not hits else len(hits)} node(s) named {text!r}"
                " — use a path like A/B or #id"
            )
        return hits[0]
    if kind is Kind.TEXT and isinstance(raw_val, str):
        return remap_wikilinks_text(raw_val.replace("\r\n", "\n"), mapper.node_map())
    if kind is Kind.STRING and isinstance(raw_val, str):
        return raw_val
    return raw_val
