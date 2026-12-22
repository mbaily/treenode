"""SQLite schema, initialisation and migrations."""

import sqlite3
import threading
import uuid
from datetime import UTC, datetime, timedelta

from treenode.errors import SchemaError

SCHEMA_VERSION = 17
ROOT_TYPE_ID = 1
ROOT_TYPE_NAME = "Node"
DEFAULT_PLANNER_PROFILE_ID = 1
DEFAULT_PLANNER_PROFILE_NAME = "Default"

# Primary key columns for every table whose rows go through the undo log.
TABLE_KEYS: dict[str, tuple[str, ...]] = {
    "type": ("id",),
    "type_default_tag": ("type_id", "tag"),
    "node": ("id",),
    "node_tag": ("node_id", "tag", "source"),
    "field_def": ("id",),
    "field_value": ("node_id", "field_def_id"),
    "bookmark": ("id",),
    "saved_search": ("id",),
    "voice_readout": ("id",),
    "planner_profile": ("id",),
    "planner_context": ("id",),
    "planner_state": ("key",),
    "node_branch": ("id",),
    "node_snapshot": ("id",),
}

# NOTE: no ON DELETE CASCADE on data tables. Every dependent row must be
# deleted explicitly through a Tx so that the deletion is recorded for undo.
DDL = """
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE type (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id INTEGER NULL REFERENCES type(id),
    position  INTEGER NOT NULL,
    name      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    icon      TEXT NULL,
    color     TEXT NULL,
    builtin   INTEGER NOT NULL DEFAULT 0,
    child_type_id INTEGER NULL REFERENCES type(id)   -- default type for new children
);

CREATE INDEX type_parent_pos ON type(parent_id, position);

CREATE TABLE type_default_tag (
    type_id INTEGER NOT NULL REFERENCES type(id),
    tag     TEXT NOT NULL,
    PRIMARY KEY (type_id, tag)
);

CREATE TABLE node (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id      INTEGER NULL REFERENCES node(id),
    position       INTEGER NOT NULL,
    type_id        INTEGER NOT NULL REFERENCES type(id),
    name           TEXT NOT NULL,
    notes          TEXT NOT NULL DEFAULT '',
    favourite      INTEGER NOT NULL DEFAULT 0,
    expanded       INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    modified_at    TEXT NOT NULL,
    deleted_at     TEXT NULL,
    deleted_batch  INTEGER NULL,
    orig_parent_id INTEGER NULL,
    orig_position  INTEGER NULL,
    branch_id      INTEGER NULL REFERENCES node_branch(id)
);
CREATE INDEX node_parent_pos ON node(parent_id, position);
CREATE INDEX node_name ON node(name);
CREATE INDEX node_type ON node(type_id);
CREATE INDEX node_deleted ON node(deleted_batch) WHERE deleted_at IS NOT NULL;
CREATE INDEX node_branch_idx ON node(branch_id) WHERE branch_id IS NOT NULL;

CREATE TABLE node_tag (
    node_id INTEGER NOT NULL REFERENCES node(id),
    tag     TEXT NOT NULL,
    source  TEXT NOT NULL CHECK (source IN ('parsed', 'manual')),
    PRIMARY KEY (node_id, tag, source)
);
CREATE INDEX node_tag_tag ON node_tag(tag);

CREATE TABLE field_def (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_kind       TEXT NOT NULL CHECK (owner_kind IN ('type', 'node')),
    owner_id         INTEGER NOT NULL,
    name             TEXT NOT NULL,
    kind             TEXT NOT NULL,
    position         INTEGER NOT NULL,
    required         INTEGER NOT NULL DEFAULT 0,
    default_value    TEXT NULL,
    min_value        TEXT NULL,
    max_value        TEXT NULL,
    regex            TEXT NULL,
    enum_values      TEXT NULL,
    rollup           TEXT NULL,
    overrides_def_id INTEGER NULL REFERENCES field_def(id),
    allow_cancelled  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX field_def_owner ON field_def(owner_kind, owner_id);

CREATE TABLE field_value (
    node_id       INTEGER NOT NULL REFERENCES node(id),
    field_def_id  INTEGER NOT NULL REFERENCES field_def(id),
    value_text    TEXT NOT NULL,
    value_num     REAL NULL,
    currency_code TEXT NULL,
    PRIMARY KEY (node_id, field_def_id)
);
CREATE INDEX field_value_def ON field_value(field_def_id, value_num);

CREATE TABLE bookmark (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    letter   TEXT NULL UNIQUE,
    name     TEXT NOT NULL,
    node_id  INTEGER NOT NULL REFERENCES node(id),
    position INTEGER NOT NULL
);

CREATE TABLE saved_search (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name      TEXT NOT NULL UNIQUE,
    query     TEXT NOT NULL,
    position  INTEGER NOT NULL,
    pinned    INTEGER NOT NULL DEFAULT 0,
    view_mode TEXT NOT NULL DEFAULT 'list' CHECK (view_mode IN ('list', 'tree'))
);

CREATE TABLE voice_readout (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    query     TEXT NOT NULL,
    max_words INTEGER NOT NULL DEFAULT 10,
    position  INTEGER NOT NULL,
    skip_tags INTEGER NOT NULL DEFAULT 0,
    pinned    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE planner_profile (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT NOT NULL UNIQUE COLLATE NOCASE,
    position INTEGER NOT NULL
);

CREATE TABLE planner_context (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id INTEGER NOT NULL DEFAULT 1 REFERENCES planner_profile(id),
    name       TEXT NOT NULL,
    tags       TEXT NOT NULL DEFAULT '[]',
    cost       REAL NOT NULL DEFAULT 1.0,
    position   INTEGER NOT NULL,
    pinned     INTEGER NOT NULL DEFAULT 0,
    UNIQUE(profile_id, name COLLATE NOCASE)
);
CREATE INDEX planner_context_profile ON planner_context(profile_id, position);

CREATE TABLE planner_state (
    key        TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

CREATE TABLE undo_group (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    label         TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    undone        INTEGER NOT NULL DEFAULT 0,
    session       TEXT NOT NULL DEFAULT 'tui',  -- who did it: undo is per session
    sync_ops_json TEXT NULL                     -- popped unsynced outbox ops (for local redo)
);
CREATE INDEX undo_group_session ON undo_group(session, undone, id);

CREATE TABLE undo_op (
    group_id INTEGER NOT NULL REFERENCES undo_group(id) ON DELETE CASCADE,
    seq      INTEGER NOT NULL,
    op       TEXT NOT NULL,
    PRIMARY KEY (group_id, seq)
);

CREATE TABLE node_snapshot (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id     INTEGER NOT NULL REFERENCES node(id),
    label       TEXT NOT NULL,
    branch_name TEXT NOT NULL DEFAULT 'main',
    node_count  INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL,
    payload     TEXT NOT NULL
);
CREATE INDEX node_snapshot_node ON node_snapshot(node_id, id);

CREATE TABLE node_branch (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id          INTEGER NOT NULL REFERENCES node(id),
    name             TEXT NOT NULL,
    is_active        INTEGER NOT NULL DEFAULT 0,
    stash_node_id    INTEGER NULL REFERENCES node(id),
    base_snapshot_id INTEGER NULL REFERENCES node_snapshot(id),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE(node_id, name COLLATE NOCASE)
);
CREATE INDEX node_branch_node ON node_branch(node_id);

CREATE TABLE db_snapshot (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    label      TEXT NOT NULL,
    node_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    payload_gz TEXT NOT NULL
);

CREATE TABLE sync_change (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name TEXT NOT NULL,
    op         TEXT NOT NULL CHECK (op IN ('i', 'u', 'd')),
    pk_json    TEXT NOT NULL,
    row_json   TEXT NULL,
    client_id  TEXT NULL,
    ts         TEXT NOT NULL
);
CREATE INDEX sync_change_table ON sync_change(table_name, seq);

CREATE TABLE sync_lww (
    entity_key TEXT PRIMARY KEY,
    ts         TEXT NOT NULL,
    writer     TEXT NOT NULL
);

CREATE TABLE sync_client_op (
    client_id   TEXT NOT NULL,
    op_id       TEXT NOT NULL,
    applied_at  TEXT NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY (client_id, op_id)
);

CREATE TABLE sync_id_map (
    client_id   TEXT NOT NULL,
    entity_kind TEXT NOT NULL,
    client_uid  TEXT NOT NULL,
    server_id   INTEGER NOT NULL,
    PRIMARY KEY (client_id, entity_kind, client_uid)
);

CREATE TABLE event_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    source     TEXT NOT NULL,
    label      TEXT NOT NULL,
    nodes_json TEXT NOT NULL DEFAULT '[]',
    node_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX event_log_created ON event_log(created_at);

CREATE TABLE event_log_node (
    event_id INTEGER NOT NULL REFERENCES event_log(id) ON DELETE CASCADE,
    node_id  INTEGER NOT NULL,
    PRIMARY KEY (event_id, node_id)
);
CREATE INDEX event_log_node_nid ON event_log_node(node_id, event_id);

CREATE TABLE sync_outbox (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id         TEXT NOT NULL UNIQUE,
    op_type       TEXT NOT NULL,
    ts            TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    undo_group_id INTEGER NULL,
    attempted     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE sync_conflict (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT NOT NULL,
    op_id        TEXT NOT NULL,
    op_type      TEXT NOT NULL,
    reason       TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);
"""


_TS_LOCK = threading.Lock()
_LAST_TS: datetime | None = None


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def monotonic_utc_now() -> str:
    """Strictly monotonic 27-char UTC microsecond ISO-8601 timestamp."""
    global _LAST_TS
    with _TS_LOCK:
        now = datetime.now(UTC)
        if _LAST_TS is not None and now <= _LAST_TS:
            now = _LAST_TS + timedelta(microseconds=1)
        _LAST_TS = now
        return now.isoformat(timespec="microseconds").replace("+00:00", "Z")


def observe_utc(ts: str) -> None:
    """Never stamp a later local edit at or before `ts`, an edit already seen here.

    Clocks differ between devices. Without this, renaming a node just pulled
    from a device whose clock runs ahead loses to the name being replaced.
    """
    global _LAST_TS
    seen = datetime.fromisoformat(ts)
    with _TS_LOCK:
        if _LAST_TS is None or seen > _LAST_TS:
            _LAST_TS = seen


def get_version(conn: sqlite3.Connection) -> int | None:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
    ).fetchone()
    if row is None:
        return None
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    return int(row[0]) if row else None


def initialize(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        if get_version(conn) is not None:  # another process got there first
            conn.execute("COMMIT")
            return
        for stmt in _split(DDL):
            conn.execute(stmt)
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [
                ("schema_version", str(SCHEMA_VERSION)),
                ("file_uuid", str(uuid.uuid4())),
                ("created_at", utc_now()),
            ],
        )
        conn.execute(
            "INSERT INTO type(id, parent_id, position, name, builtin) VALUES (?, NULL, 0, ?, 1)",
            (ROOT_TYPE_ID, ROOT_TYPE_NAME),
        )
        conn.execute(
            "INSERT INTO planner_profile(id, name, position) VALUES (?, ?, 0)",
            (DEFAULT_PLANNER_PROFILE_ID, DEFAULT_PLANNER_PROFILE_NAME),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _split(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]


# version -> function migrating from (version) to (version + 1)
def _migrate_1_to_2(conn: sqlite3.Connection) -> None:
    """Per-session undo (simultaneous editing): existing history belongs to the TUI."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) >= 2:  # migrated by another process meanwhile
            conn.execute("COMMIT")
            return
        cols = {r[1] for r in conn.execute("PRAGMA table_info(undo_group)")}
        if "session" not in cols:
            conn.execute("ALTER TABLE undo_group ADD COLUMN session TEXT NOT NULL DEFAULT 'tui'")
        conn.execute("CREATE INDEX IF NOT EXISTS undo_group_session ON undo_group(session, undone, id)")
        conn.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_2_to_3(conn: sqlite3.Connection) -> None:
    """Per-type default type for new child nodes."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) >= 3:  # migrated by another process meanwhile
            conn.execute("COMMIT")
            return
        cols = {r[1] for r in conn.execute("PRAGMA table_info(type)")}
        if "child_type_id" not in cols:
            conn.execute("ALTER TABLE type ADD COLUMN child_type_id INTEGER NULL REFERENCES type(id)")
        conn.execute("UPDATE meta SET value = '3' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_3_to_4(conn: sqlite3.Connection) -> None:
    """Node branches, node snapshots, and whole-DB snapshots."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) >= 4:
            conn.execute("COMMIT")
            return
        conn.execute("""
            CREATE TABLE IF NOT EXISTS node_snapshot (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                node_id     INTEGER NOT NULL REFERENCES node(id),
                label       TEXT NOT NULL,
                branch_name TEXT NOT NULL DEFAULT 'main',
                node_count  INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT NOT NULL,
                payload     TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS node_snapshot_node ON node_snapshot(node_id, id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS node_branch (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                node_id          INTEGER NOT NULL REFERENCES node(id),
                name             TEXT NOT NULL,
                is_active        INTEGER NOT NULL DEFAULT 0,
                stash_node_id    INTEGER NULL REFERENCES node(id),
                base_snapshot_id INTEGER NULL REFERENCES node_snapshot(id),
                created_at       TEXT NOT NULL,
                updated_at       TEXT NOT NULL,
                UNIQUE(node_id, name COLLATE NOCASE)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS node_branch_node ON node_branch(node_id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS db_snapshot (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                label      TEXT NOT NULL,
                node_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                payload_gz TEXT NOT NULL
            )
        """)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(node)")}
        if "branch_id" not in cols:
            conn.execute("ALTER TABLE node ADD COLUMN branch_id INTEGER NULL REFERENCES node_branch(id)")
        conn.execute("CREATE INDEX IF NOT EXISTS node_branch_idx ON node(branch_id) WHERE branch_id IS NOT NULL")
        conn.execute("UPDATE meta SET value = '4' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_4_to_5(conn: sqlite3.Connection) -> None:
    """Optional 'cancelled' state for checkbox fields."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) >= 5:
            conn.execute("COMMIT")
            return
        cols = {r[1] for r in conn.execute("PRAGMA table_info(field_def)")}
        if "allow_cancelled" not in cols:
            conn.execute("ALTER TABLE field_def ADD COLUMN allow_cancelled INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE meta SET value = '5' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_5_to_6(conn: sqlite3.Connection) -> None:
    """Offline PWA sync change log, field-level LWW timestamps, op idempotency, and ID map."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) >= 6:
            conn.execute("COMMIT")
            return
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_change (
                seq        INTEGER PRIMARY KEY AUTOINCREMENT,
                table_name TEXT NOT NULL,
                op         TEXT NOT NULL CHECK (op IN ('i', 'u', 'd')),
                pk_json    TEXT NOT NULL,
                row_json   TEXT NULL,
                client_id  TEXT NULL,
                ts         TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS sync_change_table ON sync_change(table_name, seq)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_lww (
                entity_key TEXT PRIMARY KEY,
                ts         TEXT NOT NULL,
                writer     TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_client_op (
                client_id   TEXT NOT NULL,
                op_id       TEXT NOT NULL,
                applied_at  TEXT NOT NULL,
                result_json TEXT NOT NULL,
                PRIMARY KEY (client_id, op_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_id_map (
                client_id   TEXT NOT NULL,
                entity_kind TEXT NOT NULL,
                client_uid  TEXT NOT NULL,
                server_id   INTEGER NOT NULL,
                PRIMARY KEY (client_id, entity_kind, client_uid)
            )
        """)
        conn.execute("UPDATE meta SET value = '6' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_6_to_7(conn: sqlite3.Connection) -> None:
    """Pinned saved searches (quick shortcuts in the web app, synced to all devices)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) >= 7:
            conn.execute("COMMIT")
            return
        cols = {r[1] for r in conn.execute("PRAGMA table_info(saved_search)")}
        if "pinned" not in cols:
            conn.execute("ALTER TABLE saved_search ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE meta SET value = '7' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_7_to_8(conn: sqlite3.Connection) -> None:
    """Append-only cross-session event log (never auto-pruned)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) >= 8:
            conn.execute("COMMIT")
            return
        conn.execute("""
            CREATE TABLE IF NOT EXISTS event_log (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                source     TEXT NOT NULL,
                label      TEXT NOT NULL,
                nodes_json TEXT NOT NULL DEFAULT '[]',
                node_count INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS event_log_created ON event_log(created_at)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS event_log_node (
                event_id INTEGER NOT NULL REFERENCES event_log(id) ON DELETE CASCADE,
                node_id  INTEGER NOT NULL,
                PRIMARY KEY (event_id, node_id)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS event_log_node_nid ON event_log_node(node_id, event_id)")
        conn.execute("UPDATE meta SET value = '8' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_8_to_9(conn: sqlite3.Connection) -> None:
    """Desktop/laptop replica outbox, conflict log, and unsynced-undo tracking."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) >= 9:
            conn.execute("COMMIT")
            return
        cols = {r[1] for r in conn.execute("PRAGMA table_info(undo_group)")}
        if "sync_ops_json" not in cols:
            conn.execute("ALTER TABLE undo_group ADD COLUMN sync_ops_json TEXT NULL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_outbox (
                seq           INTEGER PRIMARY KEY AUTOINCREMENT,
                op_id         TEXT NOT NULL UNIQUE,
                op_type       TEXT NOT NULL,
                ts            TEXT NOT NULL,
                payload_json  TEXT NOT NULL,
                undo_group_id INTEGER NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_conflict (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at   TEXT NOT NULL,
                op_id        TEXT NOT NULL,
                op_type      TEXT NOT NULL,
                reason       TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}'
            )
        """)
        conn.execute("UPDATE meta SET value = '9' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_9_to_10(conn: sqlite3.Connection) -> None:
    """Record which outbox operations may already have reached the server."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) < 10:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(sync_outbox)")}
            if "attempted" not in cols:
                conn.execute("ALTER TABLE sync_outbox ADD COLUMN attempted INTEGER NOT NULL DEFAULT 0")
            # Version 9 did not record which of these operations were sent.
            conn.execute("UPDATE sync_outbox SET attempted = 1")
            conn.execute("UPDATE meta SET value = '10' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_10_to_11(conn: sqlite3.Connection) -> None:
    """Preprogrammed voice readouts (synced across TUI and web clients)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) < 11:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS voice_readout (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    name      TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    query     TEXT NOT NULL,
                    max_words INTEGER NOT NULL DEFAULT 10,
                    position  INTEGER NOT NULL
                )
            """)
            conn.execute("UPDATE meta SET value = '11' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_11_to_12(conn: sqlite3.Connection) -> None:
    """Per-readout option to omit #tags from spoken voice output."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) < 12:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(voice_readout)")}
            if "skip_tags" not in cols:
                conn.execute("ALTER TABLE voice_readout ADD COLUMN skip_tags INTEGER NOT NULL DEFAULT 0")
            conn.execute("UPDATE meta SET value = '12' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_12_to_13(conn: sqlite3.Connection) -> None:
    """Pinned/favourite voice readouts (quick chips above the tree, synced to all devices)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) < 13:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(voice_readout)")}
            if "pinned" not in cols:
                conn.execute("ALTER TABLE voice_readout ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            conn.execute("UPDATE meta SET value = '13' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_13_to_14(conn: sqlite3.Connection) -> None:
    """Per-saved-search preferred view mode ('list' or 'tree') for pinned chips."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) < 14:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(saved_search)")}
            if "view_mode" not in cols:
                conn.execute(
                    "ALTER TABLE saved_search ADD COLUMN view_mode TEXT NOT NULL DEFAULT 'list'"
                    " CHECK (view_mode IN ('list', 'tree'))"
                )
            conn.execute("UPDATE meta SET value = '14' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_14_to_15(conn: sqlite3.Connection) -> None:
    """Store the quick-todos favourite on the node it opens."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) < 15:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(node)")}
            if "favourite" not in cols:
                conn.execute("ALTER TABLE node ADD COLUMN favourite INTEGER NOT NULL DEFAULT 0")
            # Older replicas consumed changes without the favourite column.
            conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                         "SELECT 'remote_need_full_pull', '1' FROM meta WHERE key = 'remote_url'")
            conn.execute("UPDATE meta SET value = '15' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_15_to_16(conn: sqlite3.Connection) -> None:
    """Add hashtag-based context/batch planner tables (planner_context, planner_state)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) < 16:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS planner_context (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    name     TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    tags     TEXT NOT NULL DEFAULT '[]',
                    cost     REAL NOT NULL DEFAULT 1.0,
                    position INTEGER NOT NULL,
                    pinned   INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS planner_state (
                    key        TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) "
                "SELECT 'remote_need_full_pull', '1' FROM meta WHERE key = 'remote_url'"
            )
            conn.execute("UPDATE meta SET value = '16' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _migrate_16_to_17(conn: sqlite3.Connection) -> None:
    """Add named planner profiles (`planner_profile`), per-profile `planner_context.profile_id`,
    and per-profile `planner_state` keys (`config:<id>`, `session:<id>`)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (get_version(conn) or 0) < 17:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS planner_profile (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    name     TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    position INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO planner_profile(id, name, position) VALUES (?, ?, 0)",
                (DEFAULT_PLANNER_PROFILE_ID, DEFAULT_PLANNER_PROFILE_NAME),
            )
            cols = {r[1] for r in conn.execute("PRAGMA table_info(planner_context)")}
            migrated_planner = False
            if "profile_id" not in cols:
                migrated_planner = (
                    conn.execute("SELECT 1 FROM planner_context LIMIT 1").fetchone() is not None
                )
                conn.execute(
                    """
                    CREATE TABLE planner_context_v17 (
                        id         INTEGER PRIMARY KEY AUTOINCREMENT,
                        profile_id INTEGER NOT NULL DEFAULT 1 REFERENCES planner_profile(id),
                        name       TEXT NOT NULL,
                        tags       TEXT NOT NULL DEFAULT '[]',
                        cost       REAL NOT NULL DEFAULT 1.0,
                        position   INTEGER NOT NULL,
                        pinned     INTEGER NOT NULL DEFAULT 0,
                        UNIQUE(profile_id, name COLLATE NOCASE)
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO planner_context_v17(id, profile_id, name, tags, cost, position, pinned)
                    SELECT id, 1, name, tags, cost, position, pinned FROM planner_context
                    """
                )
                conn.execute("DROP TABLE planner_context")
                conn.execute("ALTER TABLE planner_context_v17 RENAME TO planner_context")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS planner_context_profile ON planner_context(profile_id, position)"
            )
            for old_key, new_key in (("config", "config:1"), ("session", "session:1")):
                row = conn.execute(
                    "SELECT value_json FROM planner_state WHERE key = ?", (old_key,)
                ).fetchone()
                if row is not None:
                    migrated_planner = True
                    conn.execute(
                        "INSERT OR IGNORE INTO planner_state(key, value_json) VALUES (?, ?)",
                        (new_key, row[0]),
                    )
                    conn.execute("DELETE FROM planner_state WHERE key = ?", (old_key,))
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) "
                "SELECT 'remote_need_full_pull', '1' FROM meta WHERE key = 'remote_url'"
            )
            # Tell already-cached browser clients to take a full v17 snapshot so they
            # receive planner_profile(id=1), planner_context.profile_id, and config:1/session:1.
            if (
                migrated_planner
                or conn.execute("SELECT 1 FROM sync_change LIMIT 1").fetchone() is not None
            ):
                conn.execute(
                    "INSERT INTO sync_change(table_name, op, pk_json, row_json, client_id, ts) "
                    "VALUES ('__full__', 'u', '{}', NULL, NULL, ?)",
                    (utc_now(),),
                )
            conn.execute("UPDATE meta SET value = '17' WHERE key = 'schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


MIGRATIONS: dict[int, object] = {
    1: _migrate_1_to_2,
    2: _migrate_2_to_3,
    3: _migrate_3_to_4,
    4: _migrate_4_to_5,
    5: _migrate_5_to_6,
    6: _migrate_6_to_7,
    7: _migrate_7_to_8,
    8: _migrate_8_to_9,
    9: _migrate_9_to_10,
    10: _migrate_10_to_11,
    11: _migrate_11_to_12,
    12: _migrate_12_to_13,
    13: _migrate_13_to_14,
    14: _migrate_14_to_15,
    15: _migrate_15_to_16,
    16: _migrate_16_to_17,
}


def ensure_schema(conn: sqlite3.Connection, readonly: bool) -> None:
    version = get_version(conn)
    if version is None:
        other = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()
        if other is not None:
            raise SchemaError("file is an SQLite database but not a treenode database")
        if readonly:
            raise SchemaError("file is not a treenode database (cannot initialise read-only)")
        initialize(conn)
        return
    if version > SCHEMA_VERSION:
        raise SchemaError(
            f"file schema version {version} is newer than this program supports ({SCHEMA_VERSION})"
        )
    if version < SCHEMA_VERSION:
        if readonly:
            # Version 10 only adds bookkeeping for writes to the replica outbox.
            # Version 14 rows without a favourite flag read as unstarred.
            if version in (9, 14):
                return
            raise SchemaError(
                f"file schema version {version} needs migrating; open without --readonly"
            )
        while version < SCHEMA_VERSION:
            MIGRATIONS[version](conn)  # type: ignore[operator]
            version += 1
