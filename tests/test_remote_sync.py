"""Tests and randomized multi-replica sync fuzzer for desktop/laptop HTTPS sync."""

from __future__ import annotations

import base64
import json
import os
import random
import sqlite3
import stat
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from treenode import cli
from treenode.config import DEFAULTS, Config
from treenode.core import check as checkmod
from treenode.core import nodedoc, ops, subtreedoc, tagops
from treenode.core import typesys as T
from treenode.core import versioning as V
from treenode.core.remote_sync import (
    SyncAuthError,
    SyncError,
    SyncOfflineError,
    SyncServerError,
    Transport,
    build_ssl_context,
    clone_remote,
    default_local_filename,
    load_auth,
    load_ca_cert,
    normalize_remote_url,
    save_auth,
    sync_once,
)
from treenode.core.store import ConflictError, Store
from treenode.core.sync import SYNC_TABLES
from treenode.db.schema import ROOT_TYPE_ID, SCHEMA_VERSION
from treenode.errors import SchemaError, TreenodeError, ValidationError
from treenode.io import import_text
from treenode.web.app import create_app

from conftest import fuzz_seeds


# ---------------------------------------------------------------------------
# Helpers: in-process Starlette transport + snapshot comparison
# ---------------------------------------------------------------------------

def make_web_transport(
    server_store: Store,
    *,
    prefix: str = "",
    basic_auth: tuple[str, str] | None = None,
    offline: list[bool] | None = None,
    drop_after_post: list[bool] | None = None,
) -> Transport:
    """Wrap a real Starlette `create_app(server_store)` as a `Transport` callable."""
    app = create_app(server_store)
    tc = TestClient(app)

    def _transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, bytes]:
        if offline and offline[0]:
            raise SyncOfflineError("offline: simulated disconnect")
        if basic_auth is not None:
            want = "Basic " + base64.b64encode(
                f"{basic_auth[0]}:{basic_auth[1]}".encode("utf-8")
            ).decode("ascii")
            if headers.get("Authorization") != want:
                return 401, b'{"ok":false,"error":"unauthorized"}'
        # Strip scheme://host and optional subpath prefix
        from urllib.parse import urlsplit
        sp = urlsplit(url)
        path = sp.path
        if prefix and path.startswith(prefix):
            path = path[len(prefix):] or "/"
        if sp.query:
            path = f"{path}?{sp.query}"
        resp = tc.request(method, path, headers=headers, content=body)
        if method == "POST" and drop_after_post and drop_after_post[0]:
            drop_after_post[0] = False
            raise SyncOfflineError("offline: connection dropped after server applied push")
        return resp.status_code, resp.content

    return _transport


def canonical_tables(store: Store) -> dict[str, list[dict[str, Any]]]:
    """Canonical representation of all 11 SYNC_TABLES (ignoring local UI `expanded` fold state)."""
    store.sync()
    out: dict[str, list[dict[str, Any]]] = {}
    for t in SYNC_TABLES:
        rows = store.read(f'SELECT * FROM "{t}"')
        cleaned = []
        for r in rows:
            d = dict(r)
            if t == "node":
                d.pop("expanded", None)
            cleaned.append(d)
        cleaned.sort(key=lambda r: json.dumps(r, sort_keys=True))
        out[t] = cleaned
    return out


# ---------------------------------------------------------------------------
# 1. Schema migrations and read-only compatibility
# ---------------------------------------------------------------------------

def test_schema_v8_migrates_to_current(tmp_path: Path) -> None:
    db = tmp_path / "v8.db"
    s = Store.open(db)
    nid = ops.create_node(s, "Existing")
    s.close()

    # Simulate a schema v8 database
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE sync_outbox")
    conn.execute("DROP TABLE sync_conflict")
    conn.execute("UPDATE meta SET value = '8' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    # Read-only refuses unmigrated v8 cleanly
    with pytest.raises(SchemaError):
        Store.open(db, readonly=True)

    # Read-write migrates through both outbox versions.
    s2 = Store.open(db)
    try:
        assert int(s2.meta_get("schema_version", "0") or "0") == SCHEMA_VERSION
        assert s2.get("node", nid)["name"] == "Existing"
        assert s2.outbox_count() == 0
        assert s2.conflict_count() == 0
        assert not s2.is_replica
    finally:
        s2.close()


def test_schema_v9_migration_preserves_pending_edits(tmp_path: Path) -> None:
    path = tmp_path / "v9.db"
    store = Store.open(path)
    store.set_remote("https://legacy.invalid")
    node_id = ops.create_node(store, "Pending")
    outbox = store.read("SELECT op_id, payload_json FROM sync_outbox")
    store.conn.execute("ALTER TABLE sync_outbox DROP COLUMN attempted")
    store.conn.execute("UPDATE meta SET value = '9' WHERE key = 'schema_version'")
    store.close()

    store = Store.open(path, readonly=True)
    try:
        assert store.get("node", node_id)["name"] == "Pending"
        assert store.meta_get("schema_version") == "9"
    finally:
        store.close()

    store = Store.open(path)
    try:
        assert store.meta_get("schema_version") == str(SCHEMA_VERSION)
        assert store.read("SELECT op_id, payload_json FROM sync_outbox") == outbox
        assert store.scalar("SELECT attempted FROM sync_outbox") == 1
        ops.create_node(store, "Never sent")
        assert [r["attempted"] for r in store.read("SELECT attempted FROM sync_outbox ORDER BY seq")] == [1, 0]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Credentials store (0600) & URL normalization
# ---------------------------------------------------------------------------

def test_credentials_store_and_url_normalization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TREENODE_SYNC_USER", raising=False)
    monkeypatch.delenv("TREENODE_SYNC_PASSWORD", raising=False)

    clean, u, p = normalize_remote_url("https://alice:s3cr3t@notes.example.com/treenode_web/work/")
    assert clean == "https://notes.example.com/treenode_web/work"
    assert (u, p) == ("alice", "s3cr3t")
    assert default_local_filename(clean) == "work.db"

    rf = tmp_path / "remotes.json"
    save_auth(clean, "alice", "s3cr3t", path=rf)
    mode = stat.S_IMODE(os.stat(rf).st_mode)
    assert mode == 0o600
    assert load_auth(clean, path=rf) == ("alice", "s3cr3t")
    # Origin-scoped auth also covers sibling mounts on the same host
    assert load_auth("https://notes.example.com/treenode_web/personal", path=rf) == ("alice", "s3cr3t")
    assert load_auth("https://other.example.com/treenode_web/work", path=rf) is None

    # Env vars override file
    monkeypatch.setenv("TREENODE_SYNC_USER", "envuser")
    monkeypatch.setenv("TREENODE_SYNC_PASSWORD", "envpass")
    assert load_auth(clean, path=rf) == ("envuser", "envpass")

    # CA cert storage, lookup, and SSL context (clears VERIFY_X509_STRICT, keeps verification)
    monkeypatch.delenv("TREENODE_SYNC_CA_CERT", raising=False)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    fake_ca = tmp_path / "ca.crt"
    fake_ca.write_text("not-a-cert", encoding="utf-8")
    save_auth(clean, ca_cert=fake_ca, path=rf)
    assert load_ca_cert(clean, path=rf) == str(fake_ca.resolve())
    # Preserves previously saved credentials when only ca_cert is updated
    monkeypatch.delenv("TREENODE_SYNC_USER", raising=False)
    assert load_auth(clean, path=rf) == ("alice", "s3cr3t")
    with pytest.raises(SyncError, match="CA certificate file not found"):
        build_ssl_context(tmp_path / "missing.crt")
    with pytest.raises(SyncError, match="could not load CA certificate"):
        build_ssl_context(fake_ca)


# ---------------------------------------------------------------------------
# 3. Clone, Basic Auth, offline edits, temp-ID remapping & LWW conflicts
# ---------------------------------------------------------------------------

def test_clone_push_pull_with_basic_auth_and_conflicts(tmp_path: Path) -> None:
    srv_path = tmp_path / "server.db"
    srv = Store.open(srv_path)
    root = ops.create_node(srv, "Projects", notes="initial note")
    task_t = ops.create_type(srv, "Task")
    done_def = ops.add_field_def(srv, "type", task_t, "completed", "checkbox")
    t1 = ops.create_node(srv, "Alpha", parent_id=root, type_id=task_t)

    transport = make_web_transport(
        srv, prefix="/treenode_web/work", basic_auth=("matt", "pw123")
    )
    url = "https://example.test/treenode_web/work"
    rf = tmp_path / "remotes.json"

    # Without auth -> SyncAuthError
    with pytest.raises(SyncAuthError):
        clone_remote(url, tmp_path / "fail.db", remotes_file=rf, transport=transport)
    assert not (tmp_path / "fail.db").exists()

    # Clone Laptop A and Laptop B with credentials
    a_path = tmp_path / "laptop_a.db"
    b_path = tmp_path / "laptop_b.db"
    res_a = clone_remote(
        url, a_path, username="matt", password="pw123", remotes_file=rf, transport=transport
    )
    assert res_a.pulled_full
    # Laptop B uses saved credentials from remotes.json automatically!
    res_b = clone_remote(url, b_path, remotes_file=rf, transport=transport)
    assert res_b.pulled_full

    sa = Store.open(a_path)
    sb = Store.open(b_path)
    try:
        assert sa.is_replica and sb.is_replica
        # Password is never stored inside SQLite
        assert "pw123" not in (sa.remote_url() or "")

        # --- Offline edits on Laptop A ---
        # Create offline temp nodes with cross-wikilink and node_link field
        n_off1 = ops.create_node(sa, "Offline One", parent_id=root)
        assert n_off1 < 0
        n_off2 = ops.create_node(sa, "Offline Two", parent_id=n_off1, notes=f"See [[#{n_off1}]]")
        link_def = ops.add_field_def(sa, "node", n_off2, "related", "node_link")
        ops.set_field_value(sa, n_off2, link_def, n_off1)
        ops.add_manual_tags(sa, [n_off1], ["laptop-a"])
        # Edit `root` name & notes on A (earlier timestamp)
        ops.rename_node(sa, root, "Projects A")
        ops.set_notes(sa, root, "notes from A (older)")
        # Fill series with carry-over on A
        ops.toggle_checkbox(sa, [t1], "completed")
        d1 = ops.create_node(sa, "2026-12-01", parent_id=root)
        c_todo = ops.create_node(sa, "Unfinished child", parent_id=d1, type_id=task_t)
        ops.fill_series(sa, [d1], carry_uncompleted=True)

        # --- Concurrent offline edits on Laptop B (newer timestamp for root.notes) ---
        ops.set_notes(sb, root, "notes from B (newer)")
        ops.create_node(sb, "Beta from B", parent_id=root, type_id=task_t)
        ops.set_bookmark(sb, t1, letter="a", name="Alpha Mark")

        # Sync B first (so B's newer notes land on server), then sync A, then sync B!
        rb1 = sync_once(sb, remotes_file=rf, transport=transport)
        assert rb1.pushed > 0
        assert not rb1.conflicts

        ra1 = sync_once(sa, remotes_file=rf, transport=transport)
        assert ra1.pushed > 0
        # A's older root.notes lost LWW against B's newer notes -> conflict logged!
        assert len(ra1.conflicts) == 1
        assert ra1.conflicts[0]["op_type"] == "node.set_notes"
        assert sa.conflict_count() == 1
        # A's root.name ("Projects A") WON because B didn't touch name!
        assert sa.get("node", root)["name"] == "Projects A"
        assert sa.get("node", root)["notes"] == "notes from B (newer)"
        # Offline temp IDs were remapped to real positive IDs, including wikilinks & node_link!
        mapped_off1 = ra1.remapped["node"][str(n_off1)]
        mapped_off2 = ra1.remapped["node"][str(n_off2)]
        assert mapped_off1 > 0 and mapped_off2 > 0
        assert f"[[#{mapped_off1}]]" in sa.get("node", mapped_off2)["notes"]

        rb2 = sync_once(sb, remotes_file=rf, transport=transport)
        assert rb2.pulled_changes > 0 or rb2.pulled_full

        assert canonical_tables(sa) == canonical_tables(srv)
        assert canonical_tables(sb) == canonical_tables(srv)
        assert checkmod.check(srv) == []
        assert checkmod.check(sa) == []
        assert checkmod.check(sb) == []
        assert c_todo < 0  # original variable was temp; DB has only positive IDs now
        assert all(r["id"] > 0 for r in sa.read("SELECT id FROM node"))
    finally:
        sa.close()
        sb.close()
        srv.close()


# ---------------------------------------------------------------------------
# 4. Full TUI Undo & Redo (before sync, after sync, and conflict handling)
# ---------------------------------------------------------------------------

def test_replica_undo_redo_before_and_after_sync(tmp_path: Path) -> None:
    srv = Store.open(tmp_path / "srv.db")
    r0 = ops.create_node(srv, "Root")
    transport = make_web_transport(srv)
    url = "https://example.test"

    a_path = tmp_path / "a.db"
    b_path = tmp_path / "b.db"
    clone_remote(url, a_path, transport=transport)
    clone_remote(url, b_path, transport=transport)
    sa = Store.open(a_path)
    sb = Store.open(b_path)
    try:
        # Case A: Unsynced tail undo pops outbox cleanly; redo re-queues cleanly
        n1 = ops.create_node(sa, "Draft", parent_id=r0)
        ops.rename_node(sa, n1, "Draft Edited")
        assert sa.outbox_count() == 2
        assert sa.undo() is not None
        assert sa.outbox_count() == 1
        assert sa.get("node", n1)["name"] == "Draft"
        assert sa.redo() is not None
        assert sa.outbox_count() == 2
        assert sa.get("node", n1)["name"] == "Draft Edited"

        # Sync A -> temp ID n1 remapped to positive server ID (including inside undo_op!)
        res = sync_once(sa, transport=transport)
        real_n1 = res.remapped["node"][str(n1)]
        assert real_n1 > 0
        assert sa.outbox_count() == 0

        # Case B: Undo ALREADY-SYNCED edit locally (even offline!) -> syncs via tx.replay!
        assert sa.undo() is not None
        assert sa.get("node", real_n1)["name"] == "Draft"
        assert sa.outbox_count() == 1
        sync_once(sa, transport=transport)
        assert srv.get("node", real_n1)["name"] == "Draft"

        # Redo ALREADY-SYNCED undo -> syncs back to "Draft Edited"!
        assert sa.redo() is not None
        assert sa.get("node", real_n1)["name"] == "Draft Edited"
        sync_once(sa, transport=transport)
        assert srv.get("node", real_n1)["name"] == "Draft Edited"

        # Case C: Conflicting undo — B modifies same node on server; A's offline undo is skipped safely
        sync_once(sb, transport=transport)
        ops.rename_node(sb, real_n1, "Winner From B")
        sync_once(sb, transport=transport)

        # A hasn't pulled yet, undoes its own rename offline, then syncs
        assert sa.undo() is not None
        res_c = sync_once(sa, transport=transport)
        assert len(res_c.conflicts) == 1
        assert res_c.conflicts[0]["op_type"] == "tx.replay"
        # Both converge to server's winning state!
        assert sa.get("node", real_n1)["name"] == "Winner From B"
        assert canonical_tables(sa) == canonical_tables(srv)
        assert canonical_tables(sb) == canonical_tables(srv)
    finally:
        sa.close()
        sb.close()
        srv.close()


# ---------------------------------------------------------------------------
# 5. Dropped push retry (idempotency), offline resilience, file_uuid change
# ---------------------------------------------------------------------------

def test_dropped_push_idempotency_and_file_uuid_reset(tmp_path: Path) -> None:
    srv = Store.open(tmp_path / "srv.db")
    r0 = ops.create_node(srv, "Home")
    offline = [False]
    drop_post = [False]
    transport = make_web_transport(srv, offline=offline, drop_after_post=drop_post)
    url = "https://example.test"

    a_path = tmp_path / "a.db"
    clone_remote(url, a_path, transport=transport)
    sa = Store.open(a_path)
    try:
        # Offline failure preserves outbox
        offline[0] = True
        n_loc = ops.create_node(sa, "Created Offline", parent_id=r0)
        with pytest.raises(SyncOfflineError):
            sync_once(sa, transport=transport)
        assert sa.outbox_count() == 1

        # Back online, but response drops AFTER server committed the push!
        offline[0] = False
        drop_post[0] = True
        with pytest.raises(SyncOfflineError):
            sync_once(sa, transport=transport)
        assert sa.outbox_count() == 1
        assert len(srv.read("SELECT id FROM node WHERE name = 'Created Offline'")) == 1

        # Retry pushes the exact same op_id -> idempotent, zero duplicates!
        res = sync_once(sa, transport=transport)
        assert res.pushed == 1
        assert sa.outbox_count() == 0
        assert len(srv.read("SELECT id FROM node WHERE name = 'Created Offline'")) == 1
        assert canonical_tables(sa) == canonical_tables(srv)
        assert n_loc < 0

        # Server file_uuid changes (e.g. server DB replaced) -> automatic full resync!
        srv.conn.execute("UPDATE meta SET value = 'brand-new-uuid' WHERE key = 'file_uuid'")
        srv.conn.commit()
        ops.create_node(srv, "After Replacement")
        res2 = sync_once(sa, transport=transport)
        assert res2.pulled_full
        assert sa.meta_get("remote_file_uuid") == "brand-new-uuid"
        assert canonical_tables(sa) == canonical_tables(srv)
    finally:
        sa.close()
        srv.close()


def test_undo_after_lost_push_reply_and_restart(tmp_path: Path) -> None:
    from contextlib import closing

    with closing(Store.open(tmp_path / "server.db")) as server:
        drop_reply = [False]
        transport = make_web_transport(server, drop_after_post=drop_reply)
        path = tmp_path / "replica.db"
        clone_remote("https://retry.invalid", path, save_credentials=False, transport=transport)

        with closing(Store.open(path)) as replica:
            ops.create_node(replica, "Created during sync")
            original_op = replica.scalar("SELECT op_id FROM sync_outbox")
            drop_reply[0] = True
            with pytest.raises(SyncOfflineError):
                sync_once(replica, transport=transport)
            original_node, = server.index.children(None)

        with closing(Store.open(path)) as replica:
            assert replica.undo() == "Create 'Created during sync'"
            queued = replica.read("SELECT op_id, op_type, attempted FROM sync_outbox ORDER BY seq")
            assert queued[0] == {"op_id": original_op, "op_type": "node.create", "attempted": 1}
            assert queued[1]["op_type"] == "tx.replay"
            sync_once(replica, transport=transport)
            assert not server.index.children(None)
            assert replica.redo() == "Create 'Created during sync'"
            sync_once(replica, transport=transport)
            assert server.index.children(None) == [original_node]
            assert replica.outbox_count() == replica.conflict_count() == 0
            assert canonical_tables(replica) == canonical_tables(server)


def _sync_in_child_process(path: Path, pipe: Connection) -> None:
    """Send transport requests to the parent and wait for the response."""
    from contextlib import closing

    def transport(method, url, headers, body, timeout):
        pipe.send((method, url, headers, body, timeout))
        return pipe.recv()

    with pipe, closing(Store.open(path)) as replica:
        sync_once(replica, transport=transport, remotes_file=path.with_suffix(".remotes.json"))


@pytest.mark.parametrize("seed", fuzz_seeds([0, 7, 19]))
def test_replica_restart_after_lost_push_fuzz(tmp_path: Path, seed: int) -> None:
    from contextlib import closing
    from multiprocessing import get_context

    rng = random.Random(seed)
    action = rng.choice(("retry", "undo", "undo_redo", "rename", "trash", "add_child"))
    drop_retry = rng.choice((False, True))
    concurrent_edit = rng.choice((False, True))
    extra_roots = rng.randrange(4)
    child_count = rng.randrange(3)
    scenario = (
        f"seed={seed} action={action} drop_retry={drop_retry} "
        f"concurrent_edit={concurrent_edit} extra_roots={extra_roots} children={child_count}"
    )
    url = "https://restart.invalid"
    path = tmp_path / "replica.db"
    remotes = tmp_path / "replica.remotes.json"
    context = get_context("spawn")

    with closing(Store.open(tmp_path / "server.db")) as server:
        sentinel = ops.create_node(server, "Keep")
        drop_reply = [False]
        transport = make_web_transport(server, drop_after_post=drop_reply)
        clone_remote(url, path, remotes_file=remotes, transport=transport)
        with closing(Store.open(path)) as replica:
            ops.set_notes(replica, sentinel, "Queued before the crash")
            parents = [None, sentinel]
            for i in range(extra_roots):
                parents.append(ops.create_node(replica, f"Extra {i}"))
            with replica.action("Create target subtree"):
                target = ops.create_node(replica, "Target", parent_id=rng.choice(parents))
                children = [
                    ops.create_node(replica, f"Child {i}", parent_id=target)
                    for i in range(child_count)
                ]
            original_ids = [r["op_id"] for r in replica.read("SELECT op_id FROM sync_outbox ORDER BY seq")]

        parent_pipe, child_pipe = context.Pipe()
        with parent_pipe, child_pipe:
            process = context.Process(target=_sync_in_child_process, args=(path, child_pipe))
            process.start()
            child_pipe.close()
            try:
                assert parent_pipe.poll(20), f"{scenario}: no push from the client process"
                request = parent_pipe.recv()
                assert request[:2] == ("POST", f"{url}/api/sync/push"), scenario
                status, raw = transport(*request)
                reply = json.loads(raw)
                assert status == 200 and reply["ok"], (scenario, reply)
                assert [r["op_id"] for r in reply["results"]] == original_ids, scenario
                assert all(r["status"] == "applied" for r in reply["results"]), (scenario, reply)
                id_map = reply["id_map"]["node"]
                server_target = id_map[str(target)]
                server_children = [id_map[str(i)] for i in children]
                assert process.is_alive(), scenario
            finally:
                # The server has committed. The client is still waiting for the
                # reply, so killing it leaves the local push unacknowledged.
                if process.is_alive():
                    process.kill()
                process.join(20)
                assert process.exitcode not in (None, 0), scenario
                process.close()

        if concurrent_edit:
            ops.set_notes(server, sentinel, "Edited on the server after the crash")

        with closing(Store.open(path)) as replica:
            outstanding = replica.read("SELECT op_id, attempted FROM sync_outbox ORDER BY seq")
            assert [r["op_id"] for r in outstanding] == original_ids, scenario
            assert all(r["attempted"] for r in outstanding), scenario
            assert replica.index.is_live(target), scenario
            if action in ("undo", "undo_redo"):
                assert replica.undo() == "Create target subtree", scenario
                if action == "undo_redo":
                    assert replica.redo() == "Create target subtree", scenario
            elif action == "rename":
                ops.rename_node(replica, target, "Renamed")
            elif action == "trash":
                ops.trash_nodes(replica, [target])
            elif action == "add_child":
                ops.create_node(replica, "After restart", parent_id=target, notes=f"See [[#{target}]]")

            if drop_retry:
                drop_reply[0] = True
                with pytest.raises(SyncOfflineError):
                    sync_once(replica, transport=transport, remotes_file=remotes)
                assert replica.outbox_count() >= len(original_ids), scenario
            result = sync_once(replica, transport=transport, remotes_file=remotes)
            assert not result.conflicts, (scenario, result.conflicts)
            assert replica.outbox_count() == replica.conflict_count() == 0, scenario
            assert canonical_tables(replica) == canonical_tables(server), scenario
            assert checkmod.check(replica) == checkmod.check(server) == [], scenario
            assert server.get("node", sentinel)["notes"] == (
                "Edited on the server after the crash" if concurrent_edit else "Queued before the crash"
            ), scenario

            if action == "undo":
                assert server.get("node", server_target) is None, scenario
                assert all(server.get("node", i) is None for i in server_children), scenario
            else:
                expected_name = "Renamed" if action == "rename" else "Target"
                assert server.get("node", server_target)["name"] == expected_name, scenario
                assert server.index.is_live(server_target) == (action != "trash"), scenario
                rows = server.read("SELECT id FROM node WHERE name IN ('Target', 'Renamed')")
                assert [r["id"] for r in rows] == [server_target], scenario
                if action != "trash":
                    expected_children = list(server_children)
                    if action == "add_child":
                        child, = server.read("SELECT id, notes FROM node WHERE name = 'After restart'")
                        assert child["notes"] == f"See [[#{server_target}]]", scenario
                        expected_children.append(child["id"])
                    assert server.index.children(server_target) == expected_children, scenario


# ---------------------------------------------------------------------------
# 6. Subtree doc, node doc, JSON import, and local fold preservation
# ---------------------------------------------------------------------------

def test_subtreedoc_nodedoc_import_and_fold_preservation(tmp_path: Path) -> None:
    srv = Store.open(tmp_path / "srv.db")
    root = ops.create_node(srv, "Handbook", notes="v1")
    child = ops.create_node(srv, "Chapter 1", parent_id=root)
    transport = make_web_transport(srv)
    url = "https://example.test"

    a_path = tmp_path / "a.db"
    clone_remote(url, a_path, transport=transport)
    sa = Store.open(a_path)
    try:
        # Local fold state
        ops.set_expanded(sa, root, True)

        # Subtree doc edit (renames + notes + new child)
        base_txt = subtreedoc.render(sa, root)
        base = subtreedoc.parse(base_txt)
        txt = base_txt + "\n@@@   Chapter 2\nDraft body\n"
        parsed = subtreedoc.parse(txt)
        assert subtreedoc.apply(sa, root, parsed, base)

        # Node doc edit ($EDITOR style)
        nd_txt = nodedoc.render(sa, child) + "\nExtra paragraph\n"
        nodedoc.apply(sa, child, nodedoc.parse(nd_txt))

        # Spreadsheet edit on a replica
        from treenode.core.sheet import Sheet
        sh_def = ops.add_field_def(sa, "node", child, "Budget", "spreadsheet")
        ops.update_sheet(sa, child, sh_def, Sheet.empty().set_cell(0, 0, "10").set_cell(0, 1, "=A1*2"))

        sync_once(sa, transport=transport)
        assert canonical_tables(sa) == canonical_tables(srv)
        # Local expanded fold state preserved across full/delta pull!
        assert sa.get("node", root)["expanded"] == 1
    finally:
        sa.close()
        srv.close()


# ---------------------------------------------------------------------------
# 7. CLI subcommands (`clone`, `sync`, `remote`, `--no-auto-sync`)
# ---------------------------------------------------------------------------

def test_cli_parse_and_remote_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    ns = cli.parse_args(["clone", "https://example.test/work", str(tmp_path / "w.db"), "--user", "u"])
    assert ns.subcommand == "clone"
    assert ns.user == "u"

    ns2 = cli.parse_args(["sync", str(tmp_path / "w.db"), "--full"])
    assert ns2.subcommand == "sync" and ns2.full is True

    ns3 = cli.parse_args([str(tmp_path / "w.db"), "--no-auto-sync"])
    assert ns3.subcommand is None and ns3.no_auto_sync is True

    # End-to-end `remote set-url` -> `remote status` -> `remote unlink`
    db = tmp_path / "local.db"
    s = Store.open(db)
    ops.create_node(s, "Hello")
    s.close()

    assert cli.main(["remote", str(db), "set-url", "https://example.test/work/"]) == 0
    assert "https://example.test/work" in capsys.readouterr().out
    assert cli.main(["remote", str(db), "status"]) == 0
    out = capsys.readouterr().out
    assert "remote:" in out and "https://example.test/work" in out
    assert cli.main(["remote", str(db), "unlink"]) == 0
    assert "unlinked" in capsys.readouterr().out


def test_cli_clone_from_server_picker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from treenode.core import remote_sync
    from treenode.ui.app import TreenodeApp
    from treenode.ui.screens.remote_picker import RemotePicker
    from treenode.web.server import Registry, Server

    prefix = "/treenode_web"
    url = f"https://example.test{prefix}"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("TREENODE_SYNC_USER", raising=False)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_prompt_credentials", lambda _: ("user", "password"))

    registry = Registry()
    registry.add(tmp_path / "server-work.db", "work", create=True)
    registry.add(tmp_path / "server-home.db", "home", create=True)
    client = TestClient(Server(registry))
    requests: list[str] = []
    opened: list[str] = []

    def transport(method, request_url, headers, body, timeout):
        path = request_url.removeprefix(url)
        requests.append(path)
        if headers.get("Authorization") != "Basic dXNlcjpwYXNzd29yZA==":
            return 401, b""
        response = client.request(
            method, path, content=body, headers={**headers, "x-forwarded-prefix": prefix},
        )
        return response.status_code, response.content

    def make_transport(ca_cert):
        assert ca_cert == "private-ca.crt"
        return transport

    def choose(picker):
        assert [mount.name for mount in picker.mounts] == ["work", "home"]
        return "home"

    def open_replica(app):
        assert app.sync_auth == ("user", "password")
        assert app.sync_ca_cert == "private-ca.crt"
        assert app.store.remote_info()["url"] == f"{url}/home"
        opened.append(app.store.path.name)

    monkeypatch.setattr(remote_sync, "_make_urllib_transport", make_transport)
    monkeypatch.setattr(RemotePicker, "run", choose)
    monkeypatch.setattr(TreenodeApp, "run", open_replica)
    args = ["clone", url + "/", "--ca-cert", "private-ca.crt", "--no-save-auth"]
    try:
        assert cli.main(args) == 0
        assert opened == ["home.db"]
        assert requests == ["/api/mounts", "/api/mounts", "/home/api/sync/full"]
        assert not remote_sync.remotes_path().exists()

        # Even an empty destination must be left alone.
        Path("home.db").unlink()
        Path("home.db").touch()
        requests.clear()
        assert cli.main(args) == 1
        assert "destination already exists: home.db" in capsys.readouterr().err
        assert Path("home.db").stat().st_size == 0
        assert requests == ["/api/mounts", "/api/mounts"]
        assert opened == ["home.db"]

        # A specific database URL still clones and exits.
        assert cli.main(["clone", f"{url}/work", "--ca-cert", "private-ca.crt"]) == 0
        assert Path("work.db").exists()
        assert opened == ["home.db"]
    finally:
        client.close()
        registry.close_all()


def test_remote_picker_keyboard() -> None:
    import asyncio

    from treenode.core.remote_sync import RemoteMount
    from treenode.ui.screens.remote_picker import RemotePicker

    async def choose(keys: list[str], expected: str | None) -> None:
        app = RemotePicker([RemoteMount("work", False), RemoteMount("home", True)])
        async with app.run_test() as pilot:
            await pilot.press(*keys)
        assert app.return_value == expected

    asyncio.run(choose(["down", "enter"], "home"))
    asyncio.run(choose(["escape"], None))


# ---------------------------------------------------------------------------
# 8. TUI integration: status badge, `:sync`, `g y`, `:sync auto off`, `:conflicts`
# ---------------------------------------------------------------------------

def test_tui_remote_sync_and_conflicts_screen(tmp_path: Path) -> None:
    import asyncio
    from treenode.ui.app import TreenodeApp
    from treenode.ui.screens.lists import ConflictsScreen

    srv = Store.open(tmp_path / "srv.db")
    r0 = ops.create_node(srv, "Inbox", notes="server original")
    offline = [False]
    transport = make_web_transport(srv, offline=offline)
    url = "https://example.test"

    a_path = tmp_path / "tui_a.db"
    clone_remote(url, a_path, transport=transport)
    sa = Store.open(a_path)
    cfg = Config(json.loads(json.dumps(DEFAULTS)))
    cfg.data["sync"]["auto"] = False  # deterministic manual trigger in test
    cfg.data["sync"]["interval"] = 60  # trigger background passes explicitly

    app = TreenodeApp(sa, cfg, raise_errors=True, sync_transport=transport)

    async def wait_for_sync() -> None:
        async with asyncio.timeout(5):
            while app._sync_running:
                await asyncio.sleep(0.01)

    async def _run() -> None:
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            # Status bar shows replica badge
            assert "synced·manual" in app.sync_badge()

            # Make an offline edit in TUI store -> badge shows pending
            n_new = ops.create_node(sa, "From TUI", parent_id=r0)
            ops.set_notes(sa, r0, "stale tui note")
            assert "2 pending" in app.sync_badge()

            # Meanwhile server gets a newer edit on r0.notes -> will cause conflict
            ops.set_notes(srv, r0, "newer server note")

            # Trigger sync via `:sync` command (runs in background thread)
            await app.tree_screen.run_command("sync")
            assert "syncing…" in app.tree_screen.status.info
            await wait_for_sync()

            assert sa.outbox_count() == 0
            assert sa.conflict_count() == 1
            assert "!1 conflict" in app.sync_badge()
            assert sa.get("node", r0)["notes"] == "newer server note"
            assert n_new < 0

            # Toggle auto-sync live via `:sync auto on` / `:sync auto off`
            await app.tree_screen.run_command("sync auto on")
            assert app.auto_sync is True
            await app.tree_screen.run_command("sync auto off")
            assert app.auto_sync is False

            # Open `:conflicts`, copy superseded text, dismiss conflict
            await app.tree_screen.run_command("conflicts")
            await pilot.pause()
            assert isinstance(app.screen, ConflictsScreen)
            assert len(app.screen.items) == 1
            await pilot.press("d")
            await pilot.pause()
            assert sa.conflict_count() == 0
            await pilot.press("q")
            await pilot.pause()

            await app.tree_screen.run_command("sync auto on")
            status = app.tree_screen.status
            synced_info = status.info
            assert "[synced]" in synced_info
            offline[0] = True
            app._auto_sync_tick()
            assert status.info == synced_info
            await wait_for_sync()
            assert "[offline]" in status.info

            offline_info = status.info
            offline[0] = False
            app._auto_sync_tick()
            assert status.info == offline_info
            await wait_for_sync()
            assert status.info == synced_info

    try:
        asyncio.run(_run())
    finally:
        sa.close()
        srv.close()


# ---------------------------------------------------------------------------
# 9. Multi-Replica Randomized Sync Fuzzer
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("pull_pending", [True, False])
def test_tui_delete_new_node_across_sync_id_remap(tmp_path: Path, pull_pending: bool) -> None:
    import asyncio
    from threading import Event

    from treenode.ui.app import TreenodeApp

    server = Store.open(tmp_path / "server.db")
    neighbor = ops.create_node(server, "Keep this node")
    web_transport = make_web_transport(server)
    pull_started = Event()
    release_pull = Event()

    def transport(method, url, headers, body, timeout):
        if "/api/sync/pull?" in url:
            pull_started.set()
            assert release_pull.wait(10), "timed out waiting to release sync pull"
        return web_transport(method, url, headers, body, timeout)

    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    cfg = Config(json.loads(json.dumps(DEFAULTS)))
    cfg.data["sync"]["auto"] = False
    app = TreenodeApp(replica, cfg, raise_errors=True, sync_transport=transport)
    app.SYNC_INTERVAL = 60

    async def wait_for_sync() -> None:
        async with asyncio.timeout(5):
            while app._sync_running:
                await asyncio.sleep(0.01)
        assert app.sync_error is None

    async def run() -> None:
        async with app.run_test() as pilot:
            await pilot.press("o", "n", "e", "w", "enter")
            await pilot.pause()
            tree = app.tree_screen
            temp_id = tree.cursor
            assert temp_id is not None and temp_id < 0

            app.trigger_sync()
            try:
                assert await asyncio.to_thread(pull_started.wait, 5)
                server_id = server.index.children(None)[1]
                assert server_id > 0
                if not pull_pending:
                    release_pull.set()
                    await wait_for_sync()
                    assert tree.cursor == server_id

                await pilot.press("d", "d")
                assert not tree.status.error, tree.status.message
                assert tree.cursor == neighbor
                assert app.register == ("deleted", [server_id])
                assert replica.get("node", server_id)["deleted_at"] is not None
            finally:
                release_pull.set()
                await wait_for_sync()

            app.trigger_sync()
            await wait_for_sync()
            assert server.get("node", server_id)["deleted_at"] is not None
            assert server.index.children(None) == [neighbor]
            assert replica.outbox_count() == 0

    try:
        asyncio.run(run())
    finally:
        release_pull.set()
        replica.close()
        server.close()


@pytest.mark.parametrize("seed", fuzz_seeds([3, 7, 14, 16, 22, 25, 40, 94, 109]))
def test_tui_sync_command_fuzz(tmp_path: Path, seed: int) -> None:
    """Run a seeded command at a controlled point in replica sync."""
    import asyncio
    from threading import Event

    from treenode.ui.app import TreenodeApp

    rng = random.Random(seed)
    commands = ("delete", "move_up", "move_down", "indent", "outdent", "rename", "undo", "undo_redo", "redraw")
    command = rng.choice(commands)
    phase = rng.choice(("push_reply", "pull_request", "local_refresh", "sync_finished"))
    prompt_before_sync = command == "rename" and rng.choice((False, True))
    select_target = rng.choice((False, True))
    scenario = (
        f"seed={seed} phase={phase} command={command} "
        f"selected={select_target} early_prompt={prompt_before_sync}"
    )
    target = f"Target {seed}"
    renamed = f"Renamed {seed}"
    roots = [("Before", None), (target, None), ("After", None)]
    expected = {
        "delete": [roots[0], roots[2]],
        "move_up": [roots[1], roots[0], roots[2]],
        "move_down": [roots[0], roots[2], roots[1]],
        "indent": [roots[0], (target, "Before"), roots[2]],
        "outdent": roots,
        "rename": [roots[0], (renamed, None), roots[2]],
        "undo": [roots[0], roots[2]],
        "undo_redo": roots,
        "redraw": roots,
    }[command]

    server = Store.open(tmp_path / "server.db")
    first = ops.create_node(server, "Before")
    ops.create_node(server, "After")
    url = "https://fuzz.invalid"
    web_transport = make_web_transport(server)
    path = tmp_path / "replica.db"
    clone_remote(url, path, transport=web_transport, save_credentials=False)
    replica = Store.open(path)
    release = Event()
    observed = Event()
    cfg = Config(json.loads(json.dumps(DEFAULTS)))
    cfg.data["sync"].update(auto=False, interval=60)

    def transport(method, url, headers, body, timeout):
        if not observed.is_set() and phase == "push_reply" and method == "POST":
            response = web_transport(method, url, headers, body, timeout)
            observed.set()
            assert release.wait(15), "timed out holding the push reply"
            return response
        if not observed.is_set() and phase != "push_reply" and "/api/sync/pull?" in url:
            observed.set()
            assert release.wait(15), "timed out holding the pull request"
        return web_transport(method, url, headers, body, timeout)

    app = TreenodeApp(replica, cfg, raise_errors=True, sync_transport=transport)
    app.SYNC_INTERVAL = 60

    async def wait_for_sync() -> None:
        async with asyncio.timeout(10):
            while app._sync_running:
                await asyncio.sleep(0.005)
        assert app.sync_error is None, app.sync_error

    async def run() -> None:
        async with app.run_test() as pilot:
            tree = app.tree_screen
            assert tree.goto(first)
            temp_id = tree._create_at("child" if command == "outdent" else "below", target)
            assert temp_id < 0 and tree.cursor == temp_id
            if select_target:
                app.selection.add(temp_id)
            await pilot.pause()

            async def begin_rename() -> None:
                tree.run_key_action("rename")
                await pilot.pause()
                assert tree.prompting

            if prompt_before_sync:
                await begin_rename()

            app.auto_sync = True
            app._auto_sync_tick()
            try:
                assert await asyncio.to_thread(observed.wait, 10), "sync did not reach the requested phase"
                if phase == "sync_finished":
                    release.set()
                    await wait_for_sync()
                elif phase == "local_refresh":
                    assert app.check_external_changes()

                if command == "rename":
                    if not prompt_before_sync:
                        await begin_rename()
                    tree._finish_prompt(renamed)
                    await pilot.pause()
                elif command == "redraw":
                    tree.tree.refresh_labels()
                    tree.tree.get_row(tree.tree.cursor)
                else:
                    tree.run_key_action("undo" if command == "undo_redo" else command)
                    if command == "undo_redo" and not tree.status.error:
                        tree.run_key_action("redo")
                if tree.status.error:
                    pytest.fail(f"{scenario}: {tree.status.message}", pytrace=False)
            finally:
                release.set()
                await wait_for_sync()

            app._auto_sync_tick()
            await wait_for_sync()
            replica.sync()
            actual = [
                (server.index.get(i).name, server.index.get(parent).name if parent is not None else None)
                for i in server.index.walk()
                for parent in (server.index.get(i).parent_id,)
            ]
            if actual != expected:
                pytest.fail(f"{scenario}: expected {expected!r}, got {actual!r}", pytrace=False)
            assert replica.outbox_count() == 0, scenario
            assert replica.conflict_count() == 0, scenario
            assert canonical_tables(replica) == canonical_tables(server), scenario
            assert checkmod.check(replica) == checkmod.check(server) == [], scenario

    try:
        asyncio.run(run())
    except Exception as error:
        pytest.fail(f"{scenario}: {type(error).__name__}: {error}", pytrace=False)
    finally:
        release.set()
        replica.close()
        server.close()


def _pick_live(store: Store, rng: random.Random) -> int | None:
    live = list(store.index.walk())
    return rng.choice(live) if live else None


def _random_mutation(store: Store, rng: random.Random, step: int) -> None:
    """Apply one random valid mutation (including undo/redo) to `store`."""
    live = list(store.index.walk())
    trashed = [r["id"] for r in ops.trash_items(store)]
    types = [t.id for t in T.all_types(store)]
    choice = rng.randrange(28)

    try:
        if choice in (0, 1, 2) or not live:
            parent = rng.choice([None, *live]) if live else None
            tid = rng.choice(types) if types else ROOT_TYPE_ID
            name = f"N{step}" + (" #auto" if rng.random() < 0.25 else "")
            notes = f"note {step}"
            if live and rng.random() < 0.35:
                notes += f" see [[#{rng.choice(live)}]]"
            ops.create_node(store, name, parent_id=parent, type_id=tid, notes=notes)

        elif choice == 3:
            nid = rng.choice(live)
            ops.rename_node(store, nid, f"Ren{step}")

        elif choice == 4:
            nid = rng.choice(live)
            extra = f" [[#{rng.choice(live)}]]" if rng.random() < 0.3 else ""
            ops.set_notes(store, nid, f"Body {step}{extra}")

        elif choice == 5:
            nid = rng.choice(live)
            if rng.random() < 0.5:
                ops.add_manual_tags(store, [nid], [f"t{rng.randrange(5)}"])
            else:
                ops.remove_manual_tags(store, [nid], [f"t{rng.randrange(5)}"])

        elif choice == 6 and len(live) >= 2:
            nid = rng.choice(live)
            parent = rng.choice([None, *live])
            ops.move_nodes(store, [nid], parent)

        elif choice == 7:
            nid = rng.choice(live)
            ops.shift_nodes(store, [nid], rng.choice([-1, 1]))

        elif choice == 8:
            nid = rng.choice(live)
            if rng.random() < 0.5:
                ops.indent_nodes(store, [nid])
            else:
                ops.outdent_nodes(store, [nid])

        elif choice == 9:
            parent = rng.choice([None, *live])
            ops.sort_children(store, parent, key=rng.choice(["name", "created"]), descending=rng.random() < 0.5)

        elif choice == 10 and len(live) >= 2:
            nid = rng.choice(live)
            ops.trash_nodes(store, [nid])

        elif choice == 11 and trashed:
            ops.restore_nodes(store, [rng.choice(trashed)])

        elif choice == 12 and trashed and rng.random() < 0.4:
            ops.purge_nodes(store, [rng.choice(trashed)])

        elif choice == 13:
            nid = rng.choice(live)
            ops.clone_nodes(store, [nid], rng.choice([None, *live]), deep=rng.random() < 0.6)

        elif choice == 14:
            nid = rng.choice(live)
            kind = rng.choice(["string", "integer", "checkbox", "node_link"])
            fname = f"f{rng.randrange(4)}"
            did = ops.add_field_def(store, "node", nid, fname, kind)
            if kind == "string":
                ops.set_field_value(store, nid, did, f"v{step}")
            elif kind == "integer":
                ops.set_field_value(store, nid, did, str(step))
            elif kind == "checkbox":
                ops.set_field_value(store, nid, did, "true")
            elif kind == "node_link":
                ops.set_field_value(store, nid, did, rng.choice(live))

        elif choice == 15:
            nid = rng.choice(live)
            defs = ops.node_fields(store, nid)
            if defs:
                d = rng.choice(defs)
                if rng.random() < 0.3:
                    ops.clear_field_value(store, nid, d.id)
                elif d.kind.value == "string":
                    ops.set_field_value(store, nid, d.id, f"sv{step}")
                elif d.kind.value == "integer":
                    ops.set_field_value(store, nid, d.id, str(step))
                elif d.kind.value == "checkbox":
                    ops.toggle_checkbox(store, [nid], d.name, def_id=d.id)
                elif d.kind.value == "node_link":
                    ops.set_field_value(store, nid, d.id, rng.choice(live))

        elif choice == 16:
            ops.create_type(store, f"Type{step}", parent_id=rng.choice(types))

        elif choice == 17:
            nid = rng.choice(live)
            ops.change_node_type(store, [nid], rng.choice(types))

        elif choice == 18:
            nid = rng.choice(live)
            ops.set_bookmark(store, nid, name=f"BM{step}")

        elif choice == 19:
            ops.save_search(store, f"S{rng.randrange(3)}", f"t{rng.randrange(4)}")

        elif choice == 20:
            # Subtree doc edit
            nid = rng.choice(live)
            base_txt = subtreedoc.render(store, nid)
            base = subtreedoc.parse(base_txt)
            txt = base_txt + f"\n@@@   SubNew{step}\nBody {step}\n"
            subtreedoc.apply(store, nid, subtreedoc.parse(txt), base)

        elif choice == 21:
            # Undo or redo (both before and after syncing!)
            if rng.random() < 0.7:
                store.undo()
            else:
                store.redo()

        elif choice == 22:
            nid = rng.choice(live)
            ops.set_node_favourite(store, nid, not store.get("node", nid)["favourite"])

        elif choice == 23:
            ops.save_voice_readout(store, f"Voice{rng.randrange(3)}", "is:leaf", rng.randrange(10),
                                   skip_tags=rng.choice([True, False]))

        elif choice == 24:
            ops.create_planner_profile(store, f"Profile{step}")

        elif choice in (25, 26):
            pid = rng.choice(store.read("SELECT id FROM planner_profile ORDER BY id"))["id"]
            if choice == 25:
                ops.save_planner_context(store, f"Stop{step}", ["auto"], profile_id=pid)
            else:
                contexts = store.read("SELECT id FROM planner_context WHERE profile_id=? ORDER BY id", (pid,))
                ops.set_planner_session(store, {
                    "order": [f"ctx:{c['id']}" for c in contexts],
                    "paused_nodes": [rng.choice(live)],
                }, pid)

        elif choice == 27:
            from treenode.io import import_text

            root, = import_text(store, "txt", f"List{step}\n  [ ] Item{step}")
            ops.set_notes(store, store.index.children(root)[0], "pasted")
    except (TreenodeError, ConflictError, ValueError):
        pass


@pytest.mark.parametrize("seed", fuzz_seeds(range(12)))
def test_remote_sync_fuzz(tmp_path: Path, seed: int) -> None:
    """Seeded multi-replica fuzz test: 2 desktop replicas + direct server edits,
    offline periods, retries, undo/redo before & after sync -> exact convergence."""
    rng = random.Random(seed)
    srv = Store.open(tmp_path / f"srv_{seed}.db")
    drop_post = [False]
    transport = make_web_transport(srv, drop_after_post=drop_post)
    url = "https://fuzz.test"

    # Seed small initial tree
    r0 = ops.create_node(srv, "Root0", notes="start")
    ops.create_node(srv, "Child0", parent_id=r0)

    pa = tmp_path / f"a_{seed}.db"
    pb = tmp_path / f"b_{seed}.db"
    clone_remote(url, pa, transport=transport)
    clone_remote(url, pb, transport=transport)
    sa = Store.open(pa)
    sb = Store.open(pb)

    try:
        for step in range(32):
            actor = rng.choices(["a", "b", "srv", "sync_a", "sync_b", "drop_a"], weights=[5, 5, 2, 2, 2, 1])[0]
            if actor == "a":
                _random_mutation(sa, rng, step)
            elif actor == "b":
                _random_mutation(sb, rng, step)
            elif actor == "srv":
                _random_mutation(srv, rng, step)
            elif actor == "sync_a":
                sync_once(sa, transport=transport)
            elif actor == "sync_b":
                sync_once(sb, transport=transport)
            elif actor == "drop_a":
                drop_post[0] = True
                try:
                    sync_once(sa, transport=transport)
                except SyncOfflineError:
                    pass
                drop_post[0] = False

        # Final convergence round: push all pending, then pull all latest
        sync_once(sa, transport=transport)
        sync_once(sb, transport=transport)
        sync_once(sa, transport=transport)

        assert sa.outbox_count() == 0
        assert sb.outbox_count() == 0
        assert [i for i in checkmod.check(srv) if i.kind != "broken_wikilink"] == []
        assert [i for i in checkmod.check(sa) if i.kind != "broken_wikilink"] == []
        assert [i for i in checkmod.check(sb) if i.kind != "broken_wikilink"] == []
        assert canonical_tables(sa) == canonical_tables(srv)
        assert canonical_tables(sb) == canonical_tables(srv)
    finally:
        sa.close()
        sb.close()
        srv.close()


def test_legacy_replica_can_sync_then_upgrade_with_favourites(tmp_path):
    server = Store.open(tmp_path / "server.db")
    node = ops.create_node(server, "Daily")
    ops.set_node_favourite(server, node, True)
    transport = make_web_transport(server)

    def legacy_transport(method, url, headers, body, timeout):
        headers = {k: v for k, v in headers.items() if k != "X-Treenode-Schema"}
        status, data = transport(method, url, headers, body, timeout)
        if method == "GET":
            response = json.loads(data)
            if response["full"]:
                assert response["schema_version"] == 14
                assert all("favourite" not in r for r in response["tables"]["node"])
            else:
                for change in response["changes"]:
                    if change["table"] == "node" and change["row"]:
                        assert "favourite" not in change["row"]
        return status, data

    local = tmp_path / "laptop.db"
    clone_remote("https://example.test", local, transport=legacy_transport)
    replica = Store.open(local)
    try:
        ops.rename_node(server, node, "Renamed")
        sync_once(replica, transport=legacy_transport)
        assert replica.get("node", node)["name"] == "Renamed"
        assert replica.get("node", node)["favourite"] == 0
        replica.conn.execute("ALTER TABLE node DROP COLUMN favourite")
        replica.conn.execute("UPDATE meta SET value = '14' WHERE key = 'schema_version'")
        replica.close()
        replica = Store.open(local)
        assert sync_once(replica, transport=transport).pulled_full
        assert replica.get("node", node)["favourite"] == 1
    finally:
        replica.close()
        server.close()


def test_replica_import_then_edit_retry_and_undo(tmp_path):
    from treenode.io import import_text

    server = Store.open(tmp_path / "server.db")
    drop = [True]
    transport = make_web_transport(server, drop_after_post=drop)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        root, = import_text(replica, "txt", "Errands\n  [ ] Milk")
        child, = replica.index.children(root)
        field = ops.checkbox_states(replica, child)[0][0]
        ops.set_node_favourite(replica, root, True)
        ops.set_notes(replica, child, "oat")
        ops.toggle_checkbox(replica, [child], field.name)
        with pytest.raises(SyncOfflineError):
            sync_once(replica, transport=transport)
        res = sync_once(replica, transport=transport)
        assert not res.conflicts
        assert res.remapped["field_def"][str(field.id)] > 0
        real_root, real_child = replica.resolve_node_ids([root, child])
        assert server.get("node", real_root)["favourite"]
        assert server.get("node", real_child)["notes"] == "oat"
        assert ops.checkbox_states(server, real_child)[0][1] is True
        assert canonical_tables(server) == canonical_tables(replica)
        for _ in range(4):
            assert replica.undo()
        assert not sync_once(replica, transport=transport).conflicts
        assert not server.read("SELECT * FROM node")
        for _ in range(4):
            assert replica.redo()
        assert not sync_once(replica, transport=transport).conflicts
        assert canonical_tables(server) == canonical_tables(replica)
    finally:
        replica.close()
        server.close()


def test_replica_same_name_save_does_not_redirect_or_clobber(tmp_path):
    server = Store.open(tmp_path / "server.db")
    sid = ops.save_search(server, "Work", "Milk")
    vid = ops.save_voice_readout(server, "Today", "Milk")
    cid = ops.save_planner_context(server, "Desk", ["work"])
    transport = make_web_transport(server)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.update_search_query(replica, sid, "Tea")
        ops.save_voice_readout(replica, "Today", "Tea")
        ops.save_planner_context(replica, "Desk", ["home"])
        ops.rename_search(server, sid, "Renamed")
        ops.save_voice_readout(server, "Today", "Coffee")
        ops.update_planner_context(server, cid, name="Office")
        res = sync_once(replica, transport=transport)
        assert len(res.conflicts) == 3
        assert not res.remapped
        assert replica.read("SELECT name FROM planner_context") == [{"name": "Office"}]
        assert replica.get("voice_readout", vid)["query"] == "Coffee"
        assert replica.read("SELECT name, query FROM saved_search") == [{"name": "Renamed", "query": "Milk"}]
        other = ops.save_search(server, "Work", "Coffee")
        # Simulate a mapping left by an older server.
        server.conn.execute(
            "INSERT INTO sync_id_map(client_id, entity_kind, client_uid, server_id) "
            "VALUES (?, 'saved_search', ?, ?)",
            (replica.remote_info()["client_id"], str(sid), other),
        )
        ops.delete_search(replica, sid)
        assert not sync_once(replica, transport=transport).conflicts
        assert server.get("saved_search", other)["query"] == "Coffee"
        assert server.get("saved_search", sid) is None
        assert canonical_tables(server) == canonical_tables(replica)
    finally:
        replica.close()
        server.close()


def test_replica_pending_field_remap_uses_field_kind(tmp_path):
    server = Store.open(tmp_path / "server.db")
    nid = ops.create_node(server, "Owner")
    fields = {kind: ops.add_field_def(server, "node", nid, kind, kind)
              for kind in ("string", "text", "node_link")}
    transport = make_web_transport(server)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        temp = ops.create_node(replica, "New")

        def during_push(method, *args):
            result = transport(method, *args)
            if method == "POST":
                ops.set_field_value(replica, nid, fields["string"], f"#{temp}")
                ops.set_field_value(replica, nid, fields["text"], f"See [[#{temp}]]")
                ops.set_field_value(replica, nid, fields["node_link"], temp)
            return result

        first = sync_once(replica, transport=during_push)
        real = first.remapped["node"][str(temp)]
        assert first.pending == 3
        assert not sync_once(replica, transport=transport).conflicts
        values = ops.node_values(server, nid)
        assert values[fields["string"]] == f"#{temp}"
        assert values[fields["text"]] == f"See [[#{real}]]"
        assert values[fields["node_link"]] == real
    finally:
        replica.close()
        server.close()


@pytest.mark.parametrize("during_push", [False, True])
def test_replica_remaps_field_defaults_and_replay(tmp_path, store, during_push):
    child = ops.create_type(store, "Child")
    base = ops.add_field_def(store, "type", 1, "Related", "node_link")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        temp = ops.create_node(replica, "Target")
        link = f"[[#{temp}|target]]"

        def edit_defaults():
            ops.add_field_def(replica, "type", 1, "Literal", "string", default_value=link)
            ops.add_field_def(replica, "type", 1, "Notes", "text", default_value=link)
            ops.set_field_override(replica, child, base, default_value=f"#{temp}")
            ops.update_field_def(replica, base, default_value=str(temp))

        def intercept(method, *args):
            result = transport(method, *args)
            if method == "POST" and during_push:
                edit_defaults()
            return result

        if not during_push:
            edit_defaults()
        first = sync_once(replica, transport=intercept)
        assert not first.conflicts
        real = first.remapped["node"][str(temp)]
        assert replica.get("field_def", base)["default_value"] == str(real)
        if during_push:
            assert first.pending == 4
            assert not sync_once(replica, transport=transport).conflicts
        assert replica.undo() is not None
        assert not sync_once(replica, transport=transport).conflicts
        assert replica.redo() is not None
        assert replica.get("field_def", base)["default_value"] == str(real)
        assert not sync_once(replica, transport=transport).conflicts
        assert canonical_tables(store) == canonical_tables(replica)
        for tid in (1, child):
            nid = ops.create_node(store, "Later", type_id=tid)
            values = ops.node_values(store, nid)
            assert {d.name: values[d.id] for d in ops.node_fields(store, nid)} == {
                "Related": real, "Notes": f"[[#{real}|target]]", "Literal": link,
            }
    finally:
        replica.close()


@pytest.mark.parametrize("during_push", [False, True])
def test_replica_remap_keeps_original_kind_of_historical_defaults(tmp_path, store, during_push):
    owner = ops.create_node(store, "Owner")
    did = ops.add_field_def(store, "node", owner, "Ref", "string", default_value="original")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        target = ops.create_node(replica, "Target")
        def change_kind():
            ops.update_field_def(replica, did, default_value=str(target))  # literal text
            ops.update_field_def(replica, did, kind="node_link")  # same text, now an ID

        def intercept(method, *args):
            response = transport(method, *args)
            if method == "POST" and during_push:
                change_kind()
            return response

        if not during_push:
            change_kind()
        result = sync_once(replica, transport=intercept)
        if during_push:
            assert not sync_once(replica, transport=transport).conflicts
        real = result.remapped["node"][str(target)]
        assert replica.get("field_def", did)["default_value"] == str(real)
        for expected in (str(target), "original"):
            assert replica.undo() is not None
            assert replica.get("field_def", did)["default_value"] == expected
            assert not sync_once(replica, transport=transport).conflicts
            assert canonical_tables(store) == canonical_tables(replica)
    finally:
        replica.close()


def test_offline_bulk_fields_do_not_retarget_concurrent_fields(tmp_path, store):
    a, b, c = [ops.create_node(store, name) for name in "ABC"]
    old = ops.add_field_def(store, "node", a, "Price", "integer")
    ops.add_field_def(store, "node", b, "Price", "integer")
    existing = ops.add_field_def(store, "node", c, "Ref", "text")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.delete_adhoc_field_from_many(replica, [a, b, c], "Price")
        ops.add_adhoc_field_to_many(replica, [a, b, c], "Ref", "text")
        temp = next(d.id for d in ops.node_fields(replica, a) if d.name == "Ref")
        ops.set_field_value(replica, a, temp, "local")

        # Another device reuses a name, adds two fields and removes a skipped field.
        ops.delete_field_def(store, old)
        replaced = ops.add_field_def(store, "node", a, "Price", "integer")
        new = ops.add_field_def(store, "node", c, "Price", "integer")
        other = ops.add_field_def(store, "node", a, "Ref", "string")
        ops.delete_field_def(store, existing)
        result = sync_once(replica, transport=transport)
        assert store.get("field_def", replaced) and store.get("field_def", new)
        assert [d.name for d in ops.node_fields(store, b)] == ["Ref"]
        assert [d.name for d in ops.node_fields(store, c)] == ["Price"]
        assert other not in ops.node_values(store, a)
        assert str(temp) not in result.remapped["field_def"]
        assert any(c["op_type"] == "field_value.set" for c in result.conflicts)
        assert canonical_tables(store) == canonical_tables(replica)
    finally:
        replica.close()


def test_replica_datetime_fields_send_utc(tmp_path, store):
    nid = ops.create_node(store, "A")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        raw = "2026-03-07T09:15:00.123456+05:45"
        utc = "2026-03-07T03:30:00.123456Z"
        did = ops.add_field_def(replica, "type", 1, "When", "datetime", default_value=raw)
        ops.update_field_def(replica, did, min_value=raw)
        ops.add_adhoc_field_to_many(replica, [nid], "Other", "datetime", raw, max_value=raw)
        add, edit, bulk = [json.loads(r["payload_json"]) for r in
                           replica.read("SELECT payload_json FROM sync_outbox ORDER BY seq")]
        assert add["default_value"] == edit["min_value"] == bulk["max_value"] == bulk["value"] == utc
        assert not sync_once(replica, transport=transport).conflicts
        assert canonical_tables(store) == canonical_tables(replica)
    finally:
        replica.close()


def test_replica_planner_profile_session_remap_and_replay(tmp_path):
    from treenode.core import planner

    server = Store.open(tmp_path / "server.db")
    transport = make_web_transport(server)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        pid = ops.create_planner_profile(replica, "Work")
        cid = ops.save_planner_context(replica, "Office", ["office"], profile_id=pid)
        nid = ops.create_node(replica, "Report #office")
        ops.set_planner_session(replica, {"order": [f"ctx:{cid}"]}, pid)
        ops.set_planner_session(replica, {"order": [f"ctx:{cid}"], "paused_nodes": [nid]}, pid)
        result = sync_once(replica, transport=transport)
        assert not result.conflicts
        real = replica.resolve_entity_id("planner_profile", pid)
        assert real > 0
        session = planner.load_planner_session(server, real)
        assert session.order == (f"ctx:{result.remapped['planner_context'][str(cid)]}",)
        assert session.paused_nodes == (result.remapped["node"][str(nid)],)
        for replay in (replica.undo, replica.redo):
            assert replay()
            assert not sync_once(replica, transport=transport).conflicts
            assert canonical_tables(replica) == canonical_tables(server)
    finally:
        replica.close()
        server.close()


def test_readonly_remote_allows_pulls_and_resumes_writes(tmp_path):
    from treenode.errors import ReadOnlyError
    from treenode.ui.app import TreenodeApp

    server = Store.open(tmp_path / "remote.db")
    transport = make_web_transport(server)
    path = tmp_path / "local.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.create_node(replica, "First")
        sync_once(replica, transport=transport)
        second = ops.create_node(server, "Second")
        server.readonly = True
        assert sync_once(replica, transport=transport).readonly
        assert replica.get("node", second)["name"] == "Second"
        assert "remote read-only" in TreenodeApp(replica, Config(DEFAULTS)).sync_badge()
        with pytest.raises(ReadOnlyError):
            ops.create_node(replica, "Blocked")
        with pytest.raises(ReadOnlyError):
            replica.undo()
        assert replica.outbox_count() == 0
        server.readonly = False
        assert not sync_once(replica, transport=transport).readonly
        ops.create_node(replica, "Third")
        assert sync_once(replica, transport=transport).pushed == 1
    finally:
        replica.close()
        server.close()


def test_readonly_rejected_push_preserves_edits_until_writable(tmp_path):
    from treenode.core.remote_sync import SyncReadOnlyError
    from treenode.errors import ReadOnlyError

    server = Store.open(tmp_path / "remote.db")
    transport = make_web_transport(server)
    path = tmp_path / "local.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        nid = ops.create_node(replica, "Waiting")
        oid = replica.scalar("SELECT op_id FROM sync_outbox")
        server.readonly = True
        with pytest.raises(SyncReadOnlyError):
            sync_once(replica, transport=transport)
        replica.close()
        replica = Store.open(path)
        assert replica.remote_readonly
        with pytest.raises(ReadOnlyError):
            ops.rename_node(replica, nid, "Blocked")
        with pytest.raises(SyncReadOnlyError):
            sync_once(replica, transport=transport, force_full=True)
        assert replica.scalar("SELECT op_id FROM sync_outbox") == oid
        assert replica.get("node", nid)["name"] == "Waiting"
        server.readonly = False
        assert sync_once(replica, transport=transport).pushed == 1
        assert not replica.remote_readonly
        assert canonical_tables(server) == canonical_tables(replica)
    finally:
        replica.close()
        server.close()


def test_old_desktop_gets_upgrade_message_before_syncing_planner(store):
    ops.save_planner_context(store, "Office", ["office"])
    with TestClient(create_app(store)) as client:
        for path in ("/api/sync/full", "/api/sync/pull?since=0"):
            assert client.get(path).status_code == 200
            resp = client.get(path, headers={"X-Treenode-Schema": "16"})
            assert resp.status_code == 400
            assert "Upgrade treenode desktop" in resp.json()["error"]
        resp = client.post("/api/sync/push", headers={
            "X-Treenode-Schema": "16", "X-Requested-With": "treenode",
        }, json={"client_id": "old", "ops": []})
        assert resp.status_code == 400
        assert "schema 17" in resp.json()["error"]


def test_replica_event_log_server_filter_and_retry(tmp_path):
    from uihelp import run_ui

    server = Store.open(tmp_path / "server.db")
    nid = ops.create_node(server, "First")
    offline = [False]
    transport = make_web_transport(server, offline=offline)
    path = tmp_path / "local.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)

    async def scenario(ui):
        ui.app.sync_transport = transport
        await ui.cmd("log")
        log = ui.screen
        assert not log.items
        await ui.press("R")
        await ui.app.workers.wait_for_complete()
        assert [r["label"] for r in log.items] == ["Rename to 'Second'", "Create 'First'"]
        await ui.press("/")
        await ui.enter_text("Second")
        await ui.app.workers.wait_for_complete()
        assert len(log.items) == 1
        offline[0] = True
        await ui.press("r")
        await ui.app.workers.wait_for_complete()
        assert "offline" in log.lst.get_row(0).plain
        await ui.press("R")
        assert not log.items
        offline[0] = False
        await ui.press("R")
        await ui.app.workers.wait_for_complete()
        await ui.press("enter")
        assert ui.cursor_name == "Second"
        assert not replica.event_log()

    try:
        ops.rename_node(server, nid, "Second")
        sync_once(replica, transport=transport)
        run_ui(replica, scenario, config={"sync": {"auto": False}})
    finally:
        replica.close()
        server.close()


def test_replica_write_during_readonly_pull_stays_queued(tmp_path):
    server = Store.open(tmp_path / "server.db")
    transport = make_web_transport(server)
    path = tmp_path / "local.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.create_node(server, "Remote")
        server.readonly = True

        def write_during_pull(method, *args):
            result = transport(method, *args)
            ops.create_node(replica, "Local")
            return result

        result = sync_once(replica, transport=write_during_pull)
        assert result.pending == 1 and result.readonly and replica.remote_readonly
        assert replica.read("SELECT name FROM node") == [{"name": "Local"}]
        server.readonly = False
        assert sync_once(replica, transport=transport).pushed == 1
        assert canonical_tables(replica) == canonical_tables(server)
        assert replica.scalar("SELECT COUNT(*) FROM node") == 2
    finally:
        replica.close()
        server.close()


def test_tui_queued_sync_full_keeps_manual_feedback(tmp_path):
    import asyncio
    from threading import Event
    from uihelp import run_ui

    server = Store.open(tmp_path / "server.db")
    transport = make_web_transport(server)
    path = tmp_path / "local.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    started, release = Event(), Event()
    requests = []

    def pause_pull(method, url, *args):
        requests.append(url.split("?")[0].rsplit("/", 1)[1])
        if len(requests) == 1:
            started.set()
            assert release.wait(10)
        return transport(method, url, *args)

    async def scenario(ui):
        ui.app.sync_transport = pause_pull
        ui.app.trigger_sync()
        try:
            assert await asyncio.to_thread(started.wait, 5)
            await ui.app.tree_screen.run_command("sync full")
            ui.app.trigger_sync()
        finally:
            release.set()
        async with asyncio.timeout(5):
            while ui.app._sync_running:
                await asyncio.sleep(0.01)
        assert requests == ["pull", "full"]
        assert "pulled full" in ui.status

    try:
        run_ui(replica, scenario, config={"sync": {"auto": False}})
    finally:
        replica.close()
        server.close()


def test_remote_history_uses_mount_auth_and_page_cursor(store):
    from treenode.core.remote_sync import fetch_remote_events

    nid = ops.create_node(store, "One")
    with store.as_session("web:browser"):
        ops.rename_node(store, nid, "Two & three")
        ops.rename_node(store, nid, "Four")
    ops.create_node(store, "Other")
    auth = ("user", "password")
    transport = make_web_transport(store, prefix="/prefix/work", basic_auth=auth)
    url = "https://example.test/prefix/work"
    page, more = fetch_remote_events(url, auth=auth, transport=transport, limit=1, node_id=nid, source="web")
    assert more and page[0]["label"] == "Rename to 'Four'"
    older, more = fetch_remote_events(url, auth=auth, transport=transport, before_id=page[0]["id"],
                                      node_id=nid, source="web", query="Two & three")
    assert not more and [e["label"] for e in older] == ["Rename to 'Two & three'"]


def test_replaced_mount_rejects_replica_edits_until_original_returns(tmp_path):
    original = Store.open(tmp_path / "original.db")
    replacement = Store.open(tmp_path / "replacement.db")
    path = tmp_path / "local.db"
    try:
        nid = ops.create_node(original, "Original")
        assert ops.create_node(replacement, "Unrelated") == nid
        transport = make_web_transport(original)
        clone_remote("https://example.test", path, transport=transport)
        replica = Store.open(path)
        try:
            ops.rename_node(replica, nid, "Offline edit")
            with pytest.raises(SyncServerError, match="different database"):
                sync_once(replica, transport=make_web_transport(replacement))
            assert replacement.get("node", nid)["name"] == "Unrelated"
            assert replica.remote_info()["pending"] == 1
            assert sync_once(replica, transport=transport).pushed == 1
            assert original.get("node", nid)["name"] == "Offline edit"
        finally:
            replica.close()
    finally:
        original.close()
        replacement.close()


@pytest.mark.parametrize("full", [False, True])
def test_late_replica_pull_cannot_undo_another_sync(tmp_path, store, full):
    nid = ops.create_node(store, "Initial")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    first = Store.open(path)
    second = Store.open(path)
    try:
        ops.rename_node(store, nid, "Earlier")

        def slow_pull(method, *args):
            response = transport(method, *args)
            ops.rename_node(store, nid, "Latest")
            sync_once(second, transport=transport)
            return response

        result = sync_once(first, transport=slow_pull, force_full=full)
        assert first.get("node", nid)["name"] == "Latest"
        assert result.seq == store.sync_seq()
        assert first.remote_info()["seq"] == store.sync_seq()
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("damage", ["missing", "duplicate", "unknown", "bad_map", "mismatched_map", "missing_mapping"])
def test_replica_requires_exact_push_acknowledgements(tmp_path, store, damage):
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.create_node(replica, "A")
        ops.create_node(replica, "B")

        def damage_ack(method, *args):
            status, raw = transport(method, *args)
            if method == "POST":
                reply = json.loads(raw)
                results = reply["results"]
                if damage == "missing":
                    results.pop()
                elif damage == "duplicate":
                    results[1] = results[0]
                elif damage == "mismatched_map":
                    reply["id_map"]["node"]["-1"] += 10
                elif damage == "missing_mapping":
                    del reply["id_map"]["node"]["-1"]
                elif damage == "bad_map":
                    reply["id_map"]["node"]["-1"] = "bad"
                else:
                    results[0]["status"] = "pending"
                raw = json.dumps(reply).encode()
            return status, raw

        with pytest.raises(SyncServerError):
            sync_once(replica, transport=damage_ack)
        assert replica.outbox_count() == 2
        assert sync_once(replica, transport=transport).pushed == 2
        assert canonical_tables(replica) == canonical_tables(store)
        assert store.scalar("SELECT count(*) FROM node") == 2
    finally:
        replica.close()


@pytest.mark.parametrize("damage", ["gap", "wrong_file", "wrong_pk", "utf8", "missing_table", "bad_lww", "string_id", "duplicate_row", "missing_id"])
def test_bad_pull_cannot_advance_cursor_or_replace_replica(tmp_path, store, damage):
    nid = ops.create_node(store, "Original")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        initial = replica.remote_info()["seq"]
        ops.rename_node(store, nid, "First")
        ops.rename_node(store, nid, "Café 🐈")

        def damage_pull(method, *args):
            status, raw = transport(method, *args)
            reply = json.loads(raw)
            if damage == "gap":
                reply["changes"].pop(0)
            elif damage == "wrong_file":
                reply["file_uuid"] = "another"
            elif damage == "wrong_pk":
                reply["changes"][-1]["pk"]["id"] += 1
            elif damage == "bad_lww":
                reply["lww"]["node:1:name"] = "ab"
            elif damage == "string_id":
                change = reply["changes"][-1]
                change["pk"]["id"] = change["row"]["id"] = str(nid)
            elif damage == "duplicate_row":
                reply["tables"]["node"] *= 2
            elif damage == "missing_id":
                del reply["tables"]["node"][0]["id"]
            elif damage == "utf8":
                return status, raw.replace("🐈".encode(), b"\xff")
            else:
                del reply["tables"]["node"]
            return status, json.dumps(reply).encode()

        with pytest.raises(SyncServerError):
            sync_once(replica, transport=damage_pull, force_full=damage in {"missing_table", "duplicate_row", "missing_id"})
        assert replica.remote_info()["seq"] == initial
        assert replica.get("node", nid)["name"] == "Original"
        sync_once(replica, transport=transport)
        assert canonical_tables(replica) == canonical_tables(store)
    finally:
        replica.close()


def test_offline_type_edits_merge_independent_style_changes(tmp_path, store):
    tid = ops.create_type(store, "Job", icon="A", color="red")
    ops.set_type_default_tags(store, tid, ["common", "remove"])
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.set_type_style(store, tid, icon="A", color="blue")
        ops.set_type_default_tags(store, tid, ["common", "remove", "remote"])
        ops.set_type_style(replica, tid, icon="B", color="red")
        ops.set_type_default_tags(replica, tid, ["common", "local"])
        sync_once(replica, transport=transport)
        assert store.get("type", tid)["color"] == "blue"
        assert store.get("type", tid)["icon"] == "B"
        assert {r["tag"] for r in store.read("SELECT tag FROM type_default_tag WHERE type_id=?", (tid,))} == {
            "common", "remote", "local",
        }
        assert canonical_tables(replica) == canonical_tables(store)
    finally:
        replica.close()


def test_replica_saved_search_prefix_and_concurrent_rename(tmp_path, store):
    sid = ops.save_search(store, "Work", "Tea")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.update_search_query(store, sid, "Coffee")
        ops.rename_search(replica, sid, "New name")
        ops.save_search(replica, "  Another  ", "??urgent")
        assert not sync_once(replica, transport=transport).conflicts
        assert store.read("SELECT name, query FROM saved_search ORDER BY position") == [
            {"name": "New name", "query": "Coffee"}, {"name": "Another", "query": "?urgent"},
        ]
        ops.update_search_query(replica, sid, "??later")
        assert not sync_once(replica, transport=transport).conflicts
        assert store.get("saved_search", sid)["query"] == "?later"
        assert canonical_tables(replica) == canonical_tables(store)
    finally:
        replica.close()


def test_reversed_undo_delta_order_does_not_wedge_unique_bookmark_letter(tmp_path, store):
    """Undoing a bookmark shortcut reassignment emits delete/clear before restore in sync_change."""
    n1 = ops.create_node(store, "N1")
    n2 = ops.create_node(store, "N2")
    ops.set_bookmark(store, n1, letter="a")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.set_bookmark(store, n2, letter="a")
        sync_once(replica, transport=transport)
        assert canonical_tables(replica) == canonical_tables(store)

        # Undo on server restores n1's 'a' and deletes n2's bookmark.
        assert store.undo() is not None
        res = sync_once(replica, transport=transport)
        assert not res.pulled_full
        assert canonical_tables(replica) == canonical_tables(store)
    finally:
        replica.close()


def test_planner_profile_collision_with_same_named_context_converges(tmp_path, store):
    """Concurrent planner_profile dedup collision with duplicate context name must not crash remap."""
    p2 = ops.create_planner_profile(store, "Errands")
    ops.save_planner_context(store, "Office", ["office"], 1.0, profile_id=p2)
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.rename_planner_profile(store, p2, "Work")
        rp = ops.create_planner_profile(replica, "Work")
        ops.save_planner_context(replica, "Office", ["desk"], 2.0, profile_id=rp)

        res = sync_once(replica, transport=transport)
        assert res.pulled_full
        assert canonical_tables(replica) == canonical_tables(store)
    finally:
        replica.close()


def test_readonly_replica_blocks_db_snapshot_mutations(tmp_path, store):
    """DB snapshot create/delete/restore must respect remote_readonly on replicas."""
    from treenode.errors import ReadOnlyError

    ops.create_node(store, "Alpha")
    snap_id = V.create_db_snapshot(store, "Baseline")
    store.readonly = True
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        with pytest.raises(ReadOnlyError):
            V.create_db_snapshot(replica, "Blocked")
        with pytest.raises(ReadOnlyError):
            V.delete_db_snapshot(replica, snap_id)
        with pytest.raises(ReadOnlyError):
            V.restore_db_snapshot(replica, snap_id, auto_snapshot=True)
        assert replica.remote_info()["pending"] == 0
        assert len(V.list_db_snapshots(replica)) == 1
    finally:
        replica.close()


def test_v17_replica_full_pull_from_pre_v17_snapshot_without_planner_profile(tmp_path, store):
    """Full pull omitting planner_profile (pre-v17 server) must re-seed default profile 1."""
    ops.save_planner_context(store, "Home", ["home"], 1.0, profile_id=1)
    transport = make_web_transport(store)

    def pre_v17_transport(method, url, headers, body, timeout):
        status, raw = transport(method, url, headers, body, timeout)
        if method == "GET" and "/api/sync/full" in url:
            data = json.loads(raw.decode())
            data["schema_version"] = 16
            data["tables"].pop("planner_profile", None)
            return status, json.dumps(data).encode()
        return status, raw

    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=pre_v17_transport)
    replica = Store.open(path)
    try:
        profiles = replica.read("SELECT id, name FROM planner_profile")
        assert profiles == [{"id": 1, "name": "Default"}]
        assert len(replica.read("SELECT * FROM planner_context")) == 1
    finally:
        replica.close()


def test_offline_bulk_add_node_link_and_text_wikilink_to_temp_node(tmp_path, store):
    """field_def.bulk_add resolves temp node_link IDs and text wikilinks on sync."""
    n_existing = ops.create_node(store, "Existing")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        n_temp = ops.create_node(replica, "NewTarget")
        assert n_temp < 0
        ops.add_adhoc_field_to_many(replica, [n_existing], "ref", "node_link", f"#{n_temp}")
        ops.add_adhoc_field_to_many(replica, [n_existing], "bio", "text", f"See [[#{n_temp}]]")

        res = sync_once(replica, transport=transport)
        assert not res.conflicts
        real_id = res.remapped["node"][str(n_temp)]
        assert real_id > 0
        fvs = {
            r["name"]: r["value_text"]
            for r in store.read(
                "SELECT fd.name, fv.value_text FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
                "WHERE fv.node_id = ?",
                (n_existing,),
            )
        }
        assert fvs["ref"] == str(real_id)
        assert fvs["bio"] == f"See [[#{real_id}]]"
        assert canonical_tables(replica) == canonical_tables(store)
    finally:
        replica.close()


def test_offline_versioning_followup_ops_and_subtreedoc_remap(tmp_path, store):
    """Offline branch.create->switch(main), branch.fork->edit child, db_snapshot.restore->delete safety, and subtreedoc remap."""
    root = ops.create_node(store, "Root")
    ops.create_node(store, "Child", root)
    db_snap = V.create_db_snapshot(store, "Initial")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        # 1. Offline branch.create -> switch back to implicit main + delete base snapshot
        exp_bid = V.create_branch(replica, root, "exp", switch=True)
        branches = V.list_branches(replica, root)
        main_br = next(b for b in branches if b.name == "main")
        assert main_br.id < 0
        V.switch_branch(replica, root, main_br.id)
        snaps = V.list_node_snapshots(replica, root)
        base_snap = next(s for s in snaps if s.label == "Base of exp")
        V.delete_node_snapshot(replica, base_snap.id)

        # 2. Offline branch.fork -> edit cloned child before syncing
        fork_root = V.fork_branch_to_sibling(replica, exp_bid, name="Forked")
        fork_child = replica.index.children(fork_root)[0]
        assert fork_child < 0
        ops.rename_node(replica, fork_child, "ForkedChildEdited")

        res = sync_once(replica, transport=transport)
        assert not res.conflicts
        assert canonical_tables(replica) == canonical_tables(store)

        # 3. Offline db_snapshot.restore -> delete generated safety snapshot before syncing
        safety_id = V.restore_db_snapshot(replica, db_snap, auto_snapshot=True)
        assert safety_id is not None and safety_id < 0
        V.delete_db_snapshot(replica, safety_id)
        res2 = sync_once(replica, transport=transport)
        assert not res2.conflicts
        assert canonical_tables(replica) == canonical_tables(store)

        # 4. subtreedoc.apply & nodedoc.apply survive temp-ID remap while editor was open
        temp_n = ops.create_node(replica, "Draft")
        base_secs = subtreedoc.subtree_sections(replica, temp_n)
        edited_doc = subtreedoc.render_sections(base_secs) + "\n@@@   NewSub\nhello\n"
        sync_once(replica, transport=transport)  # remaps temp_n -> real_id while "in $EDITOR"
        changed = subtreedoc.apply(replica, temp_n, subtreedoc.parse(edited_doc), base_secs)
        assert changed is True
        real_n = replica.resolve_entity_id("node", temp_n)
        assert len(replica.index.children(real_n)) == 1
        assert not sync_once(replica, transport=transport).conflicts
        assert canonical_tables(replica) == canonical_tables(store)
    finally:
        replica.close()


def test_replica_delta_after_reusing_intermediate_name(tmp_path, store):
    sid = ops.save_search(store, "Original", "Tea")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.rename_search(replica, sid, "Temporary")
        ops.rename_search(replica, sid, "Final")
        ops.save_search(replica, "Temporary", "Coffee")
        result = sync_once(replica, transport=transport)
        assert result.pushed == 3 and not result.conflicts
        assert canonical_tables(replica) == canonical_tables(store)
        assert replica.remote_info()["seq"] == store.sync_seq()
    finally:
        replica.close()


def test_replica_ignores_push_response_after_remote_change(tmp_path, store):
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    other = Store.open(path)
    try:
        temp = ops.create_node(replica, "Pending")
        original = replica.read("SELECT op_id, payload_json FROM sync_outbox")

        def delayed(method, *args):
            assert method == "POST"
            response = transport(method, *args)
            other.set_remote("https://new.example.test")
            return response

        result = sync_once(replica, transport=delayed)
        assert result.pending == 1 and not result.remapped
        assert replica.read("SELECT op_id, payload_json FROM sync_outbox") == original
        assert replica.get("node", temp)["name"] == "Pending"
        # When the new URL reaches the same database, the original receipt is replayed.
        assert sync_once(replica, transport=transport).pushed == 1
        assert canonical_tables(replica) == canonical_tables(store)
        assert store.scalar("SELECT count(*) FROM node") == 1
    finally:
        other.close()
        replica.close()


def test_replica_same_push_from_two_processes_records_one_conflict(tmp_path, store):
    nid = ops.create_node(store, "Original")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    first = Store.open(path)
    second = Store.open(path)
    try:
        ops.rename_node(first, nid, "Offline")
        ops.rename_node(store, nid, "Newer")

        def slow_push(method, *args):
            response = transport(method, *args)
            if method == "POST":
                assert len(sync_once(second, transport=transport).conflicts) == 1
            return response

        late = sync_once(first, transport=slow_push)
        assert first.conflict_count() == 1
        assert not late.conflicts and late.pushed == 0
        assert canonical_tables(first) == canonical_tables(store)
    finally:
        second.close()
        first.close()


def test_replica_first_push_binds_database_before_retry(tmp_path, store):
    ops.create_node(store, "Existing")
    replica = Store.open(tmp_path / "new.db")
    replica.set_remote("https://example.test")
    transport = make_web_transport(store, drop_after_post=[True])
    try:
        ops.create_node(replica, "Offline")
        with pytest.raises(SyncOfflineError):
            sync_once(replica, transport=transport)
        assert replica.remote_info()["file_uuid"] == store.file_uuid()
        assert replica.outbox_count() == 1
        replacement = Store.memory()
        try:
            with pytest.raises(SyncServerError, match="different database"):
                sync_once(replica, transport=make_web_transport(replacement))
            assert not replacement.read("SELECT * FROM node")
            assert replica.outbox_count() == 1
        finally:
            replacement.close()
        assert sync_once(replica, transport=transport).pulled_full
        assert store.scalar("SELECT count(*) FROM node") == 2
        assert canonical_tables(replica) == canonical_tables(store)
    finally:
        replica.close()


def test_first_push_cannot_retarget_existing_permanent_ids(tmp_path, store):
    nid = ops.create_node(store, "Server")
    replica = Store.open(tmp_path / "local.db")
    try:
        local = ops.create_node(replica, "Other")
        assert local == nid
        replica.set_remote("https://example.test")
        ops.rename_node(replica, local, "Offline")
        with pytest.raises(SyncServerError, match="different database"):
            sync_once(replica, transport=make_web_transport(store))
        assert store.get("node", nid)["name"] == "Server"
        assert replica.outbox_count() == 1
        assert replica.get("node", local)["name"] == "Offline"
    finally:
        replica.close()


def test_replica_remap_snapshot_payload_and_deleted_field_undo_and_spaced_wikilinks(tmp_path, store):
    """S15: Remap node_snapshot.payload, deleted field_def undo entries, and spaced/escaped wikilinks."""
    from treenode.core import versioning as V

    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        t_offline = ops.create_type(replica, "NoteType")
        target = ops.create_node(replica, "Target", type_id=t_offline)
        host = ops.create_node(
            replica, "Host", type_id=t_offline,
            notes=rf"See [[ #{target} \| Alias ]] and [[ #{target} ]]",
        )
        link_def = ops.add_field_def(replica, "node", host, "Rel", "node_link")
        ops.set_field_value(replica, host, link_def, target)
        snap_id = V.create_node_snapshot(replica, host, "v1")
        # Delete the node_link field offline so its kind only exists in undo_op!
        ops.delete_field_def(replica, link_def)

        res = sync_once(replica, transport=transport)
        assert res.pushed > 0
        assert canonical_tables(replica) == canonical_tables(store)

        # Verify snapshot payload on replica has remapped positive orig_id, type_id, wikilinks, and node_link!
        real_target = res.remapped["node"][str(target)]
        real_type = res.remapped["type"][str(t_offline)]
        real_snap = res.remapped["node_snapshot"][str(snap_id)]
        snap_payload = json.loads(replica.get("node_snapshot", real_snap)["payload"])
        assert snap_payload["type_id"] == real_type
        assert snap_payload["notes"] == rf"See [[ #{real_target} \| Alias ]] and [[ #{real_target} ]]"
        assert snap_payload["values"][0]["value_text"] == str(real_target)
        assert snap_payload["values"][0]["value_num"] == real_target

        # Undo the field_def delete on replica after sync -> tx.replay must restore the remapped positive target!
        replica.undo()
        sync_once(replica, transport=transport)
        assert canonical_tables(replica) == canonical_tables(store)
        real_host = res.remapped["node"][str(host)]
        restored_vals = ops.node_values(store, real_host)
        assert real_target in restored_vals.values()
    finally:
        replica.close()


def test_replica_concurrent_phase2_push_aborts_stale_phase3_pull(tmp_path, store):
    """S19: If a second TUI process pushes in Phase 2 while Process 1's Phase 3 pull is in flight,
    Process 1 must abort its stale pull instead of overwriting Process 2's committed push."""
    ops.create_node(store, "Base")
    transport = make_web_transport(store)
    path = tmp_path / "shared.db"
    clone_remote("https://example.test", path, transport=transport)
    first = Store.open(path)
    second = Store.open(path)
    try:
        interleaved = False

        def race_transport(method, url, headers, body, timeout):
            nonlocal interleaved
            resp = transport(method, url, headers, body, timeout)
            if method == "GET" and "/api/sync/pull" in url and not interleaved:
                interleaved = True
                # While Process 1's GET pull (at seq=1, before B's edit) is returning,
                # Process 2 makes a local edit and completes Phase 2 push (bumping remote_sync_epoch)
                # without advancing remote_seq yet (or advancing it).
                ops.create_node(second, "FromProcess2")
                # Run Phase 2 push only on Process 2 by stopping before Phase 3's commit:
                # even a full sync_once on Process 2 works if Process 2's pull hadn't run yet,
                # so simulate Phase 2 commit with a transport whose GET fails!
                def push_only(m, u, h, b, t):
                    if m == "GET":
                        raise SyncOfflineError("stop after phase 2")
                    return transport(m, u, h, b, t)

                with pytest.raises(SyncOfflineError):
                    sync_once(second, transport=push_only)
            return resp

        sync_once(first, transport=race_transport)
        # Process 1's stale pull (which did NOT contain FromProcess2) must NOT have wiped FromProcess2!
        assert any(r["name"] == "FromProcess2" for r in first.read("SELECT name FROM node"))
        # A clean follow-up sync converges both replicas to server.
        sync_once(first, transport=transport)
        assert canonical_tables(first) == canonical_tables(store)
    finally:
        second.close()
        first.close()


def test_replica_promote_field_keeps_original_type_and_datetime_kind_change_sends_utc(tmp_path, store):
    """S13 & S21: promote_field queues concrete type_id; kind change to datetime sends UTC default/bounds."""
    t_orig = ops.create_type(store, "OriginalType")
    t_other = ops.create_type(store, "OtherType")
    nid = ops.create_node(store, "N", type_id=t_orig)
    adhoc = ops.add_field_def(store, "node", nid, "Tagline", "string")
    date_def = ops.add_field_def(store, "node", nid, "When", "date", default_value="2026-06-15")

    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        # Offline replica promotes adhoc field on OriginalType and changes date -> datetime
        ops.promote_field(replica, adhoc)
        ops.update_field_def(replica, date_def, kind="datetime")
        outbox = [
            (r["op_type"], json.loads(r["payload_json"]))
            for r in replica.read("SELECT op_type, payload_json FROM sync_outbox ORDER BY seq")
        ]
        assert outbox[0][0] == "field_def.promote"
        assert outbox[0][1]["type_id"] == t_orig
        assert outbox[1][0] == "field_def.update"
        assert outbox[1][1]["default_value"].endswith("Z")

        # Meanwhile server moves node N to OtherType!
        ops.change_node_type(store, [nid], t_other)
        sync_once(replica, transport=transport)
        # Promote must have failed cleanly (not promoted onto OtherType!).
        assert not any(d.name == "Tagline" for d in ops.T.own_field_defs(store, "type", t_other))
    finally:
        replica.close()


def test_replica_edits_during_merged_create_push(tmp_path, store):
    """The create receipt must not turn a pending delete into a permanent-ID delete."""
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        tid = ops.create_type(replica, "Task")
        pid = ops.create_planner_profile(replica, "Work")
        fresh = ops.create_type(replica, "Fresh")
        other_type = ops.create_type(store, "Task")
        other_profile = ops.create_planner_profile(store, "Work")

        def during_push(method, *args):
            response = transport(method, *args)
            if method == "POST":
                ops.delete_type(replica, tid)
                ops.delete_planner_profile(replica, pid)
                ops.rename_type(replica, fresh, "Mine")
            return response

        assert sync_once(replica, transport=during_push).pending == 3
        result = sync_once(replica, transport=transport)
        assert store.get("type", other_type) is not None
        assert store.get("planner_profile", other_profile) is not None
        assert store.scalar("SELECT id FROM type WHERE name = 'Mine'")
        assert {c["op_type"] for c in result.conflicts} == {"type.delete", "planner_profile.delete"}
        assert canonical_tables(store) == canonical_tables(replica)
    finally:
        replica.close()


def test_replica_datetime_conversion_across_zones(tmp_path, store, monkeypatch):
    import time

    if not hasattr(time, "tzset"):
        pytest.skip("requires tzset")
    n = ops.create_node(store, "Meeting")
    day = ops.add_field_def(store, "node", n, "Day", "date")
    instant = ops.add_field_def(store, "node", n, "Instant", "datetime")
    ops.set_field_value(store, n, day, "2026-03-07")
    ops.set_field_value(store, n, instant, "2026-03-06T20:00:00Z")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        with monkeypatch.context() as env:
            env.setenv("TZ", "Asia/Kathmandu")
            time.tzset()
            ops.update_field_def(replica, day, kind="datetime")
            ops.update_field_def(replica, instant, kind="date")
            local = ops.node_values(replica, n)
            env.setenv("TZ", "UTC")
            time.tzset()
            assert not sync_once(replica, transport=transport).conflicts
            assert ops.node_values(store, n) == local
            assert canonical_tables(store) == canonical_tables(replica)
    finally:
        time.tzset()
        replica.close()


def test_replica_field_text_cannot_become_a_link_on_replay(tmp_path, store):
    n = ops.create_node(store, "Owner")
    target = ops.create_node(store, "Existing")
    did = ops.add_field_def(store, "node", n, "Code", "string")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.update_field_def(store, did, kind="node_link")
        ops.set_field_value(replica, n, did, str(target))
        result = sync_once(replica, transport=transport)
        assert did not in ops.node_values(store, n)
        assert [c["op_type"] for c in result.conflicts] == ["field_value.set"]
        assert canonical_tables(store) == canonical_tables(replica)
    finally:
        replica.close()


@pytest.mark.parametrize("when", ["after", "during", "lost"])
def test_replica_undo_cannot_delete_merged_create(tmp_path, store, when):
    drop = [False]
    transport = make_web_transport(store, drop_after_post=drop)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.create_type(replica, "Task")
        ops.create_planner_profile(replica, "Work")
        tid = ops.create_type(store, "Task")
        pid = ops.create_planner_profile(store, "Work")

        def during_push(method, *args):
            reply = transport(method, *args)
            if method == "POST":
                assert replica.undo() and replica.undo()
            return reply

        if when == "lost":
            drop[0] = True
            with pytest.raises(SyncOfflineError):
                sync_once(replica, transport=transport)
            assert replica.undo() and replica.undo()
        elif when == "during":
            assert sync_once(replica, transport=during_push).pending == 2
        else:
            sync_once(replica, transport=transport)
            # Neither create inserted a row, so neither should be undoable.
            assert replica.undo() is None
        sync_once(replica, transport=transport)
        assert store.get("type", tid) and store.get("planner_profile", pid)
        assert canonical_tables(store) == canonical_tables(replica)
    finally:
        replica.close()


@pytest.mark.parametrize("with_tail", [False, True])
def test_replica_outdent_keeps_sibling_order(tmp_path, store, with_tail):
    p = ops.create_node(store, "Parent")
    kids = [ops.create_node(store, name, p) for name in "ABC"]
    tail = [ops.create_node(store, "Tail")] if with_tail else []
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        ops.outdent_nodes(replica, kids[::-1])
        expected = [p, *kids, *tail]
        assert replica.index.children(None) == expected
        assert not sync_once(replica, transport=transport).conflicts
        assert store.index.children(None) == expected
        assert replica.index.children(None) == expected
    finally:
        replica.close()


def test_replica_new_child_keeps_chosen_default_type(tmp_path, store):
    folder = ops.create_type(store, "Folder")
    task = ops.create_type(store, "Task")
    note = ops.create_type(store, "Note")
    field = ops.add_field_def(store, "type", task, "Done", "checkbox")
    ops.set_type_child_type(store, folder, task)
    parent = ops.create_node(store, "Project", type_id=folder)
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        child = ops.create_node(replica, "Draft", parent)
        ops.set_field_value(replica, child, field, True)
        ops.set_type_child_type(store, folder, note)
        result = sync_once(replica, transport=transport)
        real = result.remapped["node"][str(child)]
        assert store.get("node", real)["type_id"] == task
        assert ops.node_values(store, real)[field] is True
        assert not result.conflicts
        assert canonical_tables(store) == canonical_tables(replica)
    finally:
        replica.close()


@pytest.mark.parametrize("multiple", [False, True])
def test_replica_shift_keeps_sibling_target(tmp_path, store, multiple):
    a, b, c, d = [ops.create_node(store, name) for name in "ABCD"]
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        if multiple:
            # Insert after B after cloning but before the newer local edit.
            # A is blocked, C and D are meant to go before B.
            x = ops.create_node(store, "X", position=2)
            assert ops.shift_nodes(replica, [d, a, c], -1)
            expected = [a, c, d, b, x]
        else:
            assert ops.shift_node(replica, a, 2)
            expected = [b, c, a, d]
        assert not sync_once(replica, transport=transport).conflicts
        assert store.index.children(None) == expected
        assert replica.index.children(None) == expected
    finally:
        replica.close()


def test_replica_edit_wins_over_the_edit_it_replaced(tmp_path, store, monkeypatch):
    """The previous editor's clock may run ahead, or this one's may be slow."""
    from datetime import UTC, datetime, timedelta

    from treenode.core import sync
    from treenode.core.store import MAX_CLIENT_CLOCK_AHEAD
    from treenode.db import schema

    monkeypatch.setattr(sync, "LWW_CLOCK_AHEAD", MAX_CLIENT_CLOCK_AHEAD)
    n = ops.create_node(store, "Before")
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    ahead = (datetime.now(UTC) + timedelta(minutes=3)).isoformat()
    sync.apply_sync_ops(store, "fast phone", [
        {"op_id": "1", "type": "node.rename", "ts": ahead, "payload": {"node_id": n, "name": "Phone"}}])
    # Left by a device with a wrong date, before the server bounded them.
    store.conn.execute("INSERT INTO sync_lww VALUES ('node:99:name', '2099-01-01T00:00:00.000000Z', 'x')")
    replica = Store.open(path)
    try:
        assert sync_once(replica, force_full=True, transport=transport).changed
        assert replica.get("node", n)["name"] == "Phone"
        replica.close()
        monkeypatch.setattr(schema, "_LAST_TS", None)  # restart
        replica = Store.open(path)
        ops.rename_node(replica, n, "Later")
        assert ahead[:19] <= replica.scalar("SELECT ts FROM sync_outbox") < "2099"
        assert not sync_once(replica, transport=transport).conflicts
        assert store.get("node", n)["name"] == "Later"
        assert canonical_tables(store) == canonical_tables(replica)
    finally:
        replica.close()


@pytest.mark.parametrize("when", ["during", "after"])
def test_replica_delete_or_undo_cannot_remove_merged_search(tmp_path, store, when):
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        sid = ops.save_search(replica, "Mine", "tea")
        vid = ops.save_voice_readout(replica, "Mine", "tea")
        cid = ops.save_planner_context(replica, "Mine", ["tea"])
        real = [ops.save_search(store, "Mine", "tea"), ops.save_voice_readout(store, "Mine", "tea"),
                ops.save_planner_context(store, "Mine", ["tea"])]

        def during_push(method, *args):
            reply = transport(method, *args)
            if method == "POST":
                ops.delete_search(replica, sid)
                ops.delete_voice_readout(replica, vid)
                ops.delete_planner_context(replica, cid)
            return reply

        if when == "during":
            assert sync_once(replica, transport=during_push).pending == 3
            assert len(sync_once(replica, transport=transport).conflicts) == 3
        else:
            sync_once(replica, transport=transport)
            assert replica.undo() is None
        tables = ("saved_search", "voice_readout", "planner_context")
        assert all(store.get(table, i) for table, i in zip(tables, real, strict=True))
        assert canonical_tables(store) == canonical_tables(replica)
    finally:
        replica.close()


def test_replica_reorder_and_paste_keep_their_neighbours(tmp_path, store):
    searches = [ops.save_search(store, name, "tea") for name in "ABC"]
    types = [ops.create_type(store, name) for name in "ABC"]
    p = ops.create_node(store, "P")
    b = ops.create_node(store, "B", p)
    transport = make_web_transport(store)
    path = tmp_path / "replica.db"
    clone_remote("https://example.test", path, transport=transport)
    replica = Store.open(path)
    try:
        # Another writer first puts an entry in between and removes B.
        x = ops.save_search(store, "X", "tea")
        ops.shift_search(store, x, -1)
        ops.create_type(store, "X", position=2)
        ops.trash_nodes(store, [b])
        mine = ops.save_search(replica, "Mine", "tea")
        ops.shift_search(replica, mine, -1)
        ops.shift_search(replica, searches[2], -2)
        ops.move_type(replica, types[2], ROOT_TYPE_ID, 1)
        import_text(replica, "txt", "Pasted", where="below", target_id=b)
        assert not sync_once(replica, transport=transport).conflicts
        names = [r["name"] for r in store.read("SELECT name FROM saved_search ORDER BY position")]
        assert names.index("C") + 1 == names.index("B")
        assert [t.name for t in T.child_types(store, ROOT_TYPE_ID)] == ["A", "C", "B", "X"]
        assert [store.index.get(i).name for i in store.index.children(p)] == ["Pasted"]
        assert canonical_tables(store) == canonical_tables(replica)
    finally:
        replica.close()
