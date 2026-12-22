"""Milestone 1 tests: Schema v6 migration, JSON & delta sync API, field-level LWW,
offline temp ID remapping, idempotency, readonly rejection, and live TUI concurrency."""

import json
import sqlite3
from decimal import Decimal

import pytest
from starlette.testclient import TestClient

from treenode.core import check as C
from treenode.core import ops
from treenode.core import sync as S
from treenode.core import typesys as T
from treenode.core import versioning as V
from treenode.core.fields import Kind, Money
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from treenode.db.schema import SCHEMA_VERSION
from treenode.errors import ReadOnlyError, SchemaError
from treenode.web.app import create_app
from treenode.web.server import create_server

API_HDR = {"X-Requested-With": "treenode"}


def _op(op_id: str, op_type: str, payload: dict, ts: str) -> dict:
    return {"op_id": op_id, "type": op_type, "ts": ts, "payload": payload}


def test_legacy_named_saves_respect_conflicts_and_permanent_ids(store):
    sid = ops.save_search(store, "Shop", "Tea")
    vid = ops.save_voice_readout(store, "List", "Tea")
    stale = "2020-01-01T00:00:00Z"
    result = S.apply_sync_ops(store, "legacy", [
        _op("s", "saved_search.save", {"temp_id": sid, "name": "Shop", "query": "Oats"}, stale),
        _op("v", "voice_readout.save", {"temp_id": vid, "name": "list", "query": "Oats"}, stale),
    ])
    assert [r["status"] for r in result["results"]] == ["lww_skipped", "lww_skipped"]
    assert not result["id_map"]
    assert store.get("saved_search", sid)["query"] == "Tea"
    assert store.get("voice_readout", vid)["query"] == "Tea"

    ops.rename_search(store, sid, "Shopping")
    result = S.apply_sync_ops(store, "legacy", [
        _op("r", "saved_search.save", {"temp_id": sid, "name": "Shop", "query": "Oats"},
            "2040-01-01T00:00:00Z"),
    ])
    assert result["results"][0]["status"] == "lww_skipped"
    assert not result["id_map"]
    assert not store.scalar("SELECT id FROM saved_search WHERE name='Shop'")


# =============================================================================
# Schema v5 -> v6 migration
# =============================================================================

def test_migrate_v5_to_v6_and_readonly_check(tmp_path):
    p = tmp_path / "v5.db"
    s = Store.open(p)
    nid = ops.create_node(s, "Existing")
    s.close()

    # Roll back to v5 layout
    c = sqlite3.connect(p)
    c.executescript("""
        DROP TABLE sync_change;
        DROP TABLE sync_lww;
        DROP TABLE sync_client_op;
        DROP TABLE sync_id_map;
        UPDATE meta SET value = '5' WHERE key = 'schema_version';
    """)
    c.commit()
    c.close()

    with pytest.raises(SchemaError, match="needs migrating"):
        Store.open(p, readonly=True)

    s2 = Store.open(p)
    try:
        assert s2.scalar("SELECT value FROM meta WHERE key = 'schema_version'") == str(SCHEMA_VERSION)
        assert s2.index.get(nid).name == "Existing"
        assert s2.sync_seq() == 0
        ops.rename_node(s2, nid, "Migrated")
        assert s2.sync_seq() > 0
        assert C.check(s2) == []
    finally:
        s2.close()

    # Re-opening readonly after migration works cleanly
    ro = Store.open(p, readonly=True)
    try:
        snap = S.get_full_snapshot(ro)
        assert snap["readonly"] is True
        assert any(n["name"] == "Migrated" for n in snap["tables"]["node"])
    finally:
        ro.close()


# =============================================================================
# Timestamp normalization & LWW convergence
# =============================================================================

def test_timestamp_normalization():
    # JS 3-digit milliseconds must sort BEFORE Python 6-digit microseconds in same ms
    t_js = S.normalize_ts("2026-11-27T10:00:00.123Z")
    t_py = S.normalize_ts("2026-11-27T10:00:00.123456Z")
    t_sec = S.normalize_ts("2026-11-27T10:00:00Z")
    assert t_sec == "2026-11-27T10:00:00.000000Z"
    assert t_js == "2026-11-27T10:00:00.123000Z"
    assert t_sec < t_js < t_py


@pytest.mark.parametrize("push_order", [("A", "B"), ("B", "A")])
def test_lww_field_level_merge_and_conflict_convergence(tmp_path, push_order):
    """Independent fields merge cleanly; conflicting fields converge deterministically
    regardless of which offline client pushes first."""
    p = tmp_path / "lww.db"
    s = Store.open(p)
    try:
        nid = ops.create_node(s, "Original", notes="orig notes")
        f_price = ops.add_field_def(s, "node", nid, "price", Kind.INTEGER)
        f_note = ops.add_field_def(s, "node", nid, "memo", Kind.STRING)
        ops.set_field_value(s, nid, f_price, "10")
        ops.set_field_value(s, nid, f_note, "initial")

        # Client A (offline): edits name at T1, notes at T3, price=100 at T1, memo="from A" at T2, adds #alpha
        ops_a = [
            _op("a1", "node.rename", {"node_id": nid, "name": "Name from A"}, "2030-01-01T00:00:01.000Z"),
            _op("a2", "node.set_notes", {"node_id": nid, "notes": "Notes from A (newer)"}, "2030-01-01T00:00:03.000Z"),
            _op("a3", "field_value.set", {"node_id": nid, "def_id": f_price, "value": "100"}, "2030-01-01T00:00:01.000Z"),
            _op("a4", "field_value.set", {"node_id": nid, "def_id": f_note, "value": "from A"}, "2030-01-01T00:00:02.000Z"),
            _op("a5", "node.set_tags", {"node_id": nid, "add": ["alpha"]}, "2030-01-01T00:00:01.000Z"),
        ]
        # Client B (offline): edits name at T2 (newer!), notes at T1 (older!), clears price at T4 (newer!), adds #beta
        ops_b = [
            _op("b1", "node.rename", {"node_id": nid, "name": "Name from B (newer)"}, "2030-01-01T00:00:02.000Z"),
            _op("b2", "node.set_notes", {"node_id": nid, "notes": "Notes from B (older)"}, "2030-01-01T00:00:01.000Z"),
            _op("b3", "field_value.clear", {"node_id": nid, "def_id": f_price}, "2030-01-01T00:00:04.000Z"),
            _op("b4", "node.set_tags", {"node_id": nid, "add": ["beta"]}, "2030-01-01T00:00:01.000Z"),
        ]

        batches = {"A": ("client-a", ops_a), "B": ("client-b", ops_b)}
        for who in push_order:
            cid, batch = batches[who]
            res = S.apply_sync_ops(s, cid, batch)
            assert res["ok"] is True

        row = s.get("node", nid)
        assert row is not None
        assert row["name"] == "Name from B (newer)"
        assert row["notes"] == "Notes from A (newer)"
        vals = ops.node_values(s, nid)
        assert f_price not in vals  # T4 clear beat T1 set
        assert vals[f_note] == "from A"
        tags = ops.effective_tags(s, nid)
        assert "alpha" in tags and "beta" in tags
        assert C.check(s) == []
    finally:
        s.close()


@pytest.mark.parametrize("push_order", [("A", "B"), ("B", "A")])
def test_lww_tie_breaking_is_deterministic(tmp_path, push_order):
    p = tmp_path / "tie.db"
    s = Store.open(p)
    try:
        nid = ops.create_node(s, "Init")
        ts = "2030-05-05T12:00:00.500000Z"
        batches = {
            "A": ("client-a", [_op("a1", "node.rename", {"node_id": nid, "name": "Alpha"}, ts)]),
            "B": ("client-b", [_op("b1", "node.rename", {"node_id": nid, "name": "Beta"}, ts)]),
        }
        for who in push_order:
            S.apply_sync_ops(s, *batches[who])
        # "client-b" > "client-a", so Beta always wins regardless of push order
        assert s.get("node", nid)["name"] == "Beta"
    finally:
        s.close()


# =============================================================================
# Offline Temp ID Remapping & Idempotency
# =============================================================================

def test_bidirectional_link_sync_is_atomic_and_remaps_both_fields(store):
    replica = Store.memory()
    replica.set_remote("https://example.test/work", client_id="replica")

    def pending_ops():
        return [
            _op(row["op_id"], row["op_type"], json.loads(row["payload_json"]), row["ts"])
            for row in replica.read("SELECT * FROM sync_outbox ORDER BY seq")
        ]

    try:
        source = ops.create_node(replica, "Source")
        target = ops.create_node(replica, "Target")
        source_def, target_def = ops.add_bidirectional_node_link(replica, source, target, "Related")
        batch = pending_ops()
        assert [item["type"] for item in batch] == ["node.create", "node.create", "field_def.add_link_pair"]

        result = S.apply_sync_ops(store, "replica", batch)
        assert all(item["status"] == "applied" for item in result["results"])
        node_map = result["id_map"]["node"]
        field_map = result["id_map"]["field_def"]
        server_source, server_target = node_map[str(source)], node_map[str(target)]
        assert [field.name for field in ops.node_fields(store, server_source)] == ["Related"]
        assert [field.name for field in ops.node_fields(store, server_target)] == ["Related_back"]
        assert ops.node_values(store, server_source) == {field_map[str(source_def)]: server_target}
        assert ops.node_values(store, server_target) == {field_map[str(target_def)]: server_source}
        retry = S.apply_sync_ops(store, "replica", batch[-1:])
        assert retry["results"][0]["duplicate"]
        assert retry["id_map"]["field_def"] == field_map

        conflict = ops.add_field_def(store, "node", server_target, "Reserved_back", "text")
        ops.add_bidirectional_node_link(replica, source, target, "reserved")
        result = S.apply_sync_ops(store, "replica", pending_ops()[-1:])
        assert result["results"][0]["status"] == "error"
        assert "already exists" in result["results"][0]["error"]
        assert [field.name for field in ops.node_fields(store, server_source)] == ["Related"]
        assert store.get("field_def", conflict)["kind"] == "text"
    finally:
        replica.close()


def test_bulk_field_replay_from_older_cache(store):
    a = ops.create_node(store, "A")
    b = ops.create_node(store, "B")
    new = ops.add_field_def(store, "node", a, "New", "text")
    stale = "2020-01-01T00:00:00Z"
    result = S.apply_sync_ops(store, "offline", [
        # Before def_ids was sent, a bulk delete named every selected node.
        _op("delete", "field_def.bulk_delete", {"ids": [a, b], "name": "New"}, stale),
        # The old client skipped B. Its original field has since been deleted.
        _op("add", "field_def.bulk_add", {
            "ids": [a, b], "name": "Old", "kind": "text", "temp_ids": {str(a): -1},
        }, stale),
    ])
    assert [r["status"] for r in result["results"]] == ["lww_skipped", "applied"]
    assert store.get("field_def", new)
    assert result["id_map"]["field_def"]["-1"] > 0
    assert not ops.node_fields(store, b)


def test_temp_id_remapping_across_entities_and_multi_batch(tmp_path):
    p = tmp_path / "remap.db"
    s = Store.open(p)
    try:
        batch1 = [
            _op("o1", "type.create", {"temp_id": -100, "name": "Project"}, "2030-01-01T00:00:01Z"),
            _op("o2", "field_def.add", {
                "temp_id": -200, "owner_kind": "type", "owner_id": -100,
                "name": "Related", "kind": "node_link",
            }, "2030-01-01T00:00:02Z"),
            _op("o3", "node.create", {
                "temp_id": -1, "name": "RootProj", "type_id": -100,
            }, "2030-01-01T00:00:03Z"),
            _op("o4", "node.create", {
                "temp_id": -2, "name": "ChildTask", "parent_id": -1,
                "notes": "See [[#-1]] and [[#-1#Overview|Proj]]!",
            }, "2030-01-01T00:00:04Z"),
            _op("o5", "field_value.set", {
                "node_id": -1, "def_id": -200, "value": "#-2",
            }, "2030-01-01T00:00:05Z"),
            _op("o6", "field_def.add", {
                "temp_id": -201, "owner_kind": "node", "owner_id": -2,
                "name": "budget", "kind": "currency", "value": "50 USD",
            }, "2030-01-01T00:00:06Z"),
            _op("o7", "bookmark.add", {
                "temp_id": -300, "node_id": -1, "letter": "p", "name": "My Proj",
            }, "2030-01-01T00:00:07Z"),
        ]
        r1 = S.apply_sync_ops(s, "cid-1", batch1)
        assert all(r["status"] == "applied" for r in r1["results"]), r1
        nmap = r1["id_map"]["node"]
        tmap = r1["id_map"]["type"]
        fmap = r1["id_map"]["field_def"]
        bmap = r1["id_map"]["bookmark"]

        root_id = nmap["-1"]
        child_id = nmap["-2"]
        proj_tid = tmap["-100"]
        rel_did = fmap["-200"]
        bud_did = fmap["-201"]
        bm_id = bmap["-300"]

        assert root_id > 0 and child_id > 0
        assert s.get("node", child_id)["parent_id"] == root_id
        assert s.get("node", root_id)["type_id"] == proj_tid
        assert s.get("node", child_id)["notes"] == f"See [[#{root_id}]] and [[#{root_id}#Overview|Proj]]!"
        assert ops.node_values(s, root_id)[rel_did] == child_id
        assert ops.node_values(s, child_id)[bud_did] == Money(Decimal("50"), "USD")
        assert s.get("bookmark", bm_id)["node_id"] == root_id

        # Retry exact same batch1 -> idempotent, no duplicates, returns same id_map!
        r1_retry = S.apply_sync_ops(s, "cid-1", batch1)
        assert all(r.get("duplicate") is True for r in r1_retry["results"])
        assert r1_retry["id_map"]["node"]["-1"] == root_id
        assert len(s.index.roots()) == 1

        # Batch 2 referencing temp IDs created in Batch 1!
        batch2 = [
            _op("o8", "node.rename", {"node_id": -2, "name": "ChildTask Updated"}, "2030-01-01T00:00:08Z"),
            _op("o9", "field_value.set", {"node_id": -2, "def_id": -201, "value": "75 USD"}, "2030-01-01T00:00:09Z"),
            _op("o10", "bookmark.rename", {"bookmark_id": -300, "name": "Renamed Proj"}, "2030-01-01T00:00:10Z"),
        ]
        r2 = S.apply_sync_ops(s, "cid-1", batch2)
        assert all(r["status"] == "applied" for r in r2["results"]), r2
        assert s.get("node", child_id)["name"] == "ChildTask Updated"
        assert ops.node_values(s, child_id)[bud_did] == Money(Decimal("75"), "USD")
        assert s.get("bookmark", bm_id)["name"] == "Renamed Proj"
        assert C.check(s) == []
    finally:
        s.close()


# =============================================================================
# Full Op Coverage (Sheets, Branches, Snapshots, Types, Searches, Undo/Redo)
# =============================================================================

def test_sync_all_domain_ops_and_delta_pull(tmp_path):
    p = tmp_path / "all_ops.db"
    s = Store.open(p)
    try:
        seq0 = s.sync_seq()
        sheet = Sheet.empty().set_cell(0, 0, "10").set_cell(0, 1, "=A1*3")

        batch = [
            _op("1", "node.create", {"temp_id": -1, "name": "A #tag1"}, "2030-01-01T00:00:01Z"),
            _op("2", "node.create", {"temp_id": -2, "name": "B"}, "2030-01-01T00:00:02Z"),
            _op("3", "node.shift", {"ids": [-2], "delta": -1}, "2030-01-01T00:00:03Z"),
            _op("4", "node.indent", {"ids": [-1]}, "2030-01-01T00:00:04Z"),
            _op("5", "node.outdent", {"ids": [-1]}, "2030-01-01T00:00:05Z"),
            _op("6", "field_def.add", {"temp_id": -10, "owner_kind": "node", "owner_id": -1, "name": "Calc", "kind": "spreadsheet"}, "2030-01-01T00:00:06Z"),
            _op("7", "sheet.update", {"node_id": -1, "def_id": -10, "sheet_json": sheet.dumps(), "label": "Set sheet"}, "2030-01-01T00:00:07Z"),
            _op("8", "saved_search.save", {"temp_id": -20, "name": "T1", "query": "#tag1"}, "2030-01-01T00:00:08Z"),
            _op("9", "tag.rename", {"old": "tag1", "new": "tag2"}, "2030-01-01T00:00:09Z"),
            _op("10", "node_snapshot.create", {"temp_id": -30, "node_id": -1, "label": "v1"}, "2030-01-01T00:00:10Z"),
            _op("11", "branch.create", {"temp_id": -40, "node_id": -1, "name": "alt", "switch": True}, "2030-01-01T00:00:11Z"),
            _op("12", "node.rename", {"node_id": -1, "name": "A on alt"}, "2030-01-01T00:00:12Z"),
            _op("13", "branch.rename", {"branch_id": -40, "name": "alt2"}, "2030-01-01T00:00:13Z"),
            _op("14", "branch.fork", {"temp_id": -3, "branch_id": -40, "name": "Forked A"}, "2030-01-01T00:00:14Z"),
            _op("15", "branch.promote", {"branch_id": -40}, "2030-01-01T00:00:15Z"),
            _op("16", "db_snapshot.create", {"temp_id": -50, "label": "snap-1"}, "2030-01-01T00:00:16Z"),
        ]
        res = S.apply_sync_ops(s, "cid-all", batch)
        assert all(r["status"] == "applied" for r in res["results"]), res

        a_id = res["id_map"]["node"]["-1"]
        calc_did = res["id_map"]["field_def"]["-10"]
        fork_id = res["id_map"]["node"]["-3"]
        snap_id = res["id_map"]["db_snapshot"]["-50"]

        assert s.get("node", a_id)["name"] == "A on alt"
        assert s.get("node", fork_id)["name"] == "Forked A"
        # After branch create+promote, the active ad-hoc Calc def has a fresh id
        live_calc = ops.spreadsheet_fields(s, a_id)[0].id
        assert ops.node_values(s, a_id)[live_calc].evaluate()["B1"].display == "30"
        assert len(V.list_db_snapshots(s)) == 1

        # Incremental pull from seq0 contains changes including db_snapshot
        delta = S.get_changes_since(s, seq0)
        assert delta["full"] is False
        assert delta["seq"] == res["seq"]
        tables_seen = {c["table"] for c in delta["changes"]}
        assert {"node", "field_def", "field_value", "saved_search", "db_snapshot"} <= tables_seen

        # Up-to-date pull returns empty changes
        empty = S.get_changes_since(s, delta["seq"])
        assert empty["full"] is False and empty["changes"] == []

        # Wrong file_uuid forces full snapshot
        wrong_uuid = S.get_changes_since(s, delta["seq"], file_uuid="00000000-0000-0000-0000-000000000000")
        assert wrong_uuid["full"] is True

        # Restoring DB snapshot emits __full__ marker so pulling clients get full snapshot
        r_rest = S.apply_sync_ops(s, "cid-all", [
            _op("17", "node.create", {"temp_id": -4, "name": "TempAfterSnap"}, "2030-01-01T00:00:17Z"),
            _op("18", "db_snapshot.restore", {"snapshot_id": snap_id, "auto_snapshot": False}, "2030-01-01T00:00:18Z"),
        ])
        assert all(r["status"] == "applied" for r in r_rest["results"])
        pull_after_restore = S.get_changes_since(s, delta["seq"])
        assert pull_after_restore["full"] is True
        assert all(n["name"] != "TempAfterSnap" for n in pull_after_restore["tables"]["node"])
        assert C.check(s) == []
    finally:
        s.close()


# =============================================================================
# HTTP Endpoints, CSRF, Readonly, Subpaths, & Live TUI Concurrency
# =============================================================================

def test_http_sync_api_tui_concurrency_and_readonly(tmp_path):
    db = tmp_path / "live.db"
    tui = Store.open(db)
    n0 = ops.create_node(tui, "From TUI")
    web_store = Store.open(db, session="web")
    app = create_app(web_store)

    try:
        with TestClient(app, base_url="http://testserver") as c:
            # 1. Meta & Full sync
            m = c.get("/api/meta")
            assert m.status_code == 200 and m.json()["ok"] is True
            file_uuid = m.json()["file_uuid"]

            full = c.get("/api/sync/full")
            assert full.status_code == 200
            fd = full.json()
            assert fd["full"] is True
            assert fd["file_uuid"] == file_uuid
            assert any(n["name"] == "From TUI" for n in fd["tables"]["node"])
            seq = fd["seq"]

            # 2. CSRF protection on push
            assert c.post("/api/sync/push", json={"client_id": "c1", "ops": []}).status_code == 403
            assert c.post(
                "/api/sync/push",
                json={"client_id": "c1", "ops": []},
                headers=API_HDR | {"Origin": "http://evil.example"},
            ).status_code == 403

            # 3. Push from browser client -> TUI sees it live via sync()!
            r = c.post(
                "/api/sync/push",
                json={
                    "client_id": "pwa-1",
                    "ops": [
                        _op("p1", "node.create", {"temp_id": -1, "name": "From PWA", "parent_id": n0}, "2030-01-01T00:00:01Z"),
                    ],
                },
                headers=API_HDR | {"Origin": "http://testserver"},
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["ok"] is True
            pwa_nid = body["id_map"]["node"]["-1"]

            assert tui.sync() is True
            assert tui.index.get(pwa_nid).name == "From PWA"
            assert tui.index.get(pwa_nid).parent_id == n0

            # 4. TUI edits & undo -> browser sees deltas via /api/sync/pull!
            ops.rename_node(tui, n0, "Renamed in TUI")
            pull1 = c.get(f"/api/sync/pull?since={body['seq']}&file_uuid={file_uuid}").json()
            assert pull1["full"] is False
            assert any(ch["table"] == "node" and ch["row"] and ch["row"]["name"] == "Renamed in TUI"
                       for ch in pull1["changes"])

            assert tui.undo() == "Rename to 'Renamed in TUI'"
            pull2 = c.get(f"/api/sync/pull?since={pull1['seq']}&file_uuid={file_uuid}").json()
            assert any(ch["table"] == "node" and ch["row"] and ch["row"]["name"] == "From TUI"
                       for ch in pull2["changes"])

            # 5. Export JSON endpoint
            exp = c.get("/api/export/json")
            assert exp.status_code == 200
            assert exp.json()["format"] == "treenode"
    finally:
        tui.close()
        web_store.close()

    # 6. Readonly mount rejects push with 403 while allowing pull/full
    ro_store = Store.open(db, readonly=True, session="web")
    try:
        with TestClient(create_app(ro_store), base_url="http://testserver") as c:
            assert c.get("/api/sync/full").status_code == 200
            assert c.get("/api/sync/pull?since=0").status_code == 200
            bad = c.post(
                "/api/sync/push",
                json={"client_id": "c1", "ops": [_op("x", "node.create", {"name": "Nope"}, "2030-01-01T00:00:01Z")]},
                headers=API_HDR,
            )
            assert bad.status_code == 403
            assert bad.json()["ok"] is False
    finally:
        ro_store.close()


def test_multi_mount_api_and_forwarded_prefix(tmp_path):
    db = tmp_path / "work.db"
    s = Store.open(db)
    ops.create_node(s, "Alpha")
    s.close()

    srv = create_server(token="tok", mounts_file=tmp_path / "mounts.json")
    srv.registry.add(db, "work")
    try:
        c = TestClient(srv)
        r = c.get("/api/mounts", headers={"X-Forwarded-Prefix": "/treenode_web"})
        assert r.status_code == 200
        data = r.json()
        assert data["prefix"] == "/treenode_web"
        assert len(data["mounts"]) == 1
        assert data["mounts"][0]["name"] == "work"
        assert data["mounts"][0]["url"] == "/treenode_web/work/"
        assert data["mounts"][0]["file_uuid"]

        full = c.get("/work/api/sync/full", headers={"X-Forwarded-Prefix": "/treenode_web"})
        assert full.status_code == 200
        assert any(n["name"] == "Alpha" for n in full.json()["tables"]["node"])
    finally:
        srv.registry.close_all()


def test_phase2_sync_ops_tools_api_and_mounts_live_count(tmp_path):
    """Verify Phase 2 sync ops, Tools API (import/export/check/repair/backup),
    and Phase 3 live-node count consistency on mounts."""
    db = tmp_path / "tools.db"
    st = Store.open(db, session="web")
    a = ops.create_node(st, "Alpha")
    b = ops.create_node(st, "Beta")
    st.close()

    srv = create_server(token="tok", mounts_file=tmp_path / "mounts.json")
    srv.registry.add(db, "tools")
    try:
        c = TestClient(srv, base_url="http://testserver")
        hdr = API_HDR | {"Origin": "http://testserver"}

        # 1. Sync ops: bulk_tags, paste_outline, trash + restore_batch, bookmark.set_letter, undo.clear
        r = c.post(
            "/tools/api/sync/push",
            json={
                "client_id": "c1",
                "ops": [
                    _op("op-bt", "node.bulk_tags", {"ids": [a, b], "add": ["work", "home"], "remove": ["home"]}, "2030-01-01T00:00:01Z"),
                    _op("op-po", "node.paste_outline", {"parent_id": a, "text": "Child1\n  Grand1\nChild2\n"}, "2030-01-01T00:00:02Z"),
                    _op("op-pos", "node.paste_outline", {"parent_id": None, "where": "below", "target_id": a, "text": "[x] Sib1\n[C] Sib2\n"}, "2030-01-01T00:00:02.500000Z"),
                    _op("op-bm", "bookmark.add", {"temp_id": -1, "node_id": a, "name": "Alpha"}, "2030-01-01T00:00:03Z"),
                    _op("op-bml", "bookmark.set_letter", {"bookmark_id": -1, "letter": "k"}, "2030-01-01T00:00:04Z"),
                ],
            },
            headers=hdr,
        )
        assert r.status_code == 200 and r.json()["ok"] is True
        snap = c.get("/tools/api/sync/full").json()
        assert any(t["node_id"] == a and t["tag"] == "work" for t in snap["tables"]["node_tag"])
        assert any(t["node_id"] == b and t["tag"] == "work" for t in snap["tables"]["node_tag"])
        assert any(n["name"] == "Grand1" for n in snap["tables"]["node"])
        roots_ordered = sorted(
            [n for n in snap["tables"]["node"] if n["parent_id"] is None and n["deleted_at"] is None and n["branch_id"] is None],
            key=lambda n: n["position"],
        )
        assert [n["name"] for n in roots_ordered] == ["Alpha", "Sib1", "Sib2", "Beta"]
        sib1 = next(n for n in roots_ordered if n["name"] == "Sib1")
        sib2 = next(n for n in roots_ordered if n["name"] == "Sib2")
        assert any(fv["node_id"] == sib1["id"] and fv["value_text"] == "true" for fv in snap["tables"]["field_value"])
        assert any(fv["node_id"] == sib2["id"] and fv["value_text"] == "cancelled" for fv in snap["tables"]["field_value"])
        assert any(bm["letter"] == "k" and bm["node_id"] == a for bm in snap["tables"]["bookmark"])

        # Trash Beta and check that mounts HTML bootstrap & /api/mounts agree on live node count!
        r2 = c.post(
            "/tools/api/sync/push",
            json={"client_id": "c1", "ops": [_op("op-tr", "node.trash", {"ids": [b]}, "2030-01-01T00:00:05Z")]},
            headers=hdr,
        )
        assert r2.status_code == 200
        mounts_api = c.get("/api/mounts").json()["mounts"]
        root_html = c.get("/").text
        assert f'"nodes":{mounts_api[0]["nodes"]}' in root_html

        # Restore batch via trash.restore_batch
        snap2 = c.get("/tools/api/sync/full").json()
        batch_num = next(n["deleted_batch"] for n in snap2["tables"]["node"] if n["id"] == b)
        r3 = c.post(
            "/tools/api/sync/push",
            json={"client_id": "c1", "ops": [_op("op-rb", "trash.restore_batch", {"batch": batch_num}, "2030-01-01T00:00:06Z")]},
            headers=hdr,
        )
        assert r3.status_code == 200 and r3.json()["results"][0]["status"] == "applied"

        # undo.clear
        r4 = c.post(
            "/tools/api/sync/push",
            json={"client_id": "c1", "ops": [_op("op-uc", "undo.clear", {}, "2030-01-01T00:00:07Z")]},
            headers=hdr,
        )
        assert r4.status_code == 200 and r4.json()["undo_history"] == []

        # 2. Export all 5 formats + Import + Check + Repair + Backup
        for fmt in ("json", "opml", "md", "csv", "txt"):
            exp = c.get(f"/tools/api/export/{fmt}")
            assert exp.status_code == 200, fmt
            assert len(exp.text) > 0

        imp = c.post(
            "/tools/api/import/txt",
            json={"text": "ImportedRoot\n  ImportedChild\n", "parent_id": None},
            headers=hdr,
        )
        assert imp.status_code == 200 and imp.json()["count"] == 1

        chk = c.get("/tools/api/check")
        assert chk.status_code == 200 and chk.json()["ok"] is True

        rep = c.post("/tools/api/repair", json={}, headers=hdr)
        assert rep.status_code == 200 and rep.json()["ok"] is True

        bak = c.post("/tools/api/backup", json={}, headers=hdr)
        assert bak.status_code == 200 and bak.json()["ok"] is True
        assert (tmp_path / bak.json()["filename"]).exists()
    finally:
        srv.registry.close_all()


def test_sync_saved_search_shift_and_import_text(tmp_path):
    p = tmp_path / "extra_ops.db"
    s = Store.open(p)
    try:
        s1 = ops.save_search(s, "First", "#a")
        s2 = ops.save_search(s, "Second", "#b")
        s3 = ops.save_search(s, "Third", "#c")
        r = S.apply_sync_ops(s, "c1", [
            _op("sh1", "saved_search.shift", {"search_id": s1, "delta": 1}, "2030-01-01T00:00:01Z"),
            _op("sh2", "saved_search.shift", {"search_id": s3, "delta": -1}, "2030-01-01T00:00:02Z"),
        ])
        assert all(x["status"] == "applied" for x in r["results"])
        assert [row["id"] for row in s.read("SELECT id FROM saved_search ORDER BY position, id")] == [s2, s3, s1]

        # Import OPML, Markdown, and CSV via node.import_text sync op
        opml_text = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<opml version="2.0"><head><title>t</title></head><body>'
            '<outline text="OpmlRoot" _note="Note1"><outline text="OpmlKid" /></outline>'
            '</body></opml>'
        )
        md_text = "# MdRoot\n- MdKid\n"
        csv_text = "path,type,tags,notes\nCsvRoot,Node,t1,hi\nCsvRoot/CsvKid,Node,,\n"
        r2 = S.apply_sync_ops(s, "c1", [
            _op("imp1", "node.import_text", {"fmt": "opml", "text": opml_text, "parent_id": None}, "2030-01-01T00:00:03Z"),
            _op("imp2", "node.import_text", {"fmt": "md", "text": md_text, "parent_id": None}, "2030-01-01T00:00:04Z"),
            _op("imp3", "node.import_text", {"fmt": "csv", "text": csv_text, "parent_id": None}, "2030-01-01T00:00:05Z"),
        ])
        assert all(x["status"] == "applied" for x in r2["results"])
        all_names = [s.index.get(nid).name for nid in s.index.walk()]
        assert "OpmlRoot" in all_names and "OpmlKid" in all_names
        assert "MdRoot" in all_names and "MdKid" in all_names
        assert "CsvRoot" in all_names and "CsvKid" in all_names
    finally:
        s.close()


def test_synced_edits_stamp_rows_with_the_edit_timestamp(tmp_path):
    """The server stamps rows of a synced edit with the edit's own timestamp, so
    the client's optimistic rows equal the server's echo (no second local write).
    A timestamp too far in the future falls back to the server clock."""
    from datetime import UTC, datetime, timedelta

    from treenode.db.schema import utc_now

    s = Store.open(tmp_path / "stamps.db")
    try:
        r = S.apply_sync_ops(s, "c1", [
            _op("c", "node.create", {"temp_id": -1, "name": "N"}, "2026-03-04T05:06:07.123456Z"),
        ])
        nid = r["id_map"]["node"]["-1"]
        row = s.get("node", nid)
        assert row["created_at"] == row["modified_at"] == "2026-03-04T05:06:07.123456Z"

        S.apply_sync_ops(s, "c1", [
            _op("r", "node.rename", {"node_id": nid, "name": "M"}, "2026-03-04T05:06:08Z"),
        ])
        assert s.get("node", nid)["modified_at"] == "2026-03-04T05:06:08.000000Z"

        future = (datetime.now(UTC) + timedelta(days=2)).isoformat().replace("+00:00", "Z")
        before = utc_now()
        S.apply_sync_ops(s, "c1", [_op("f", "node.rename", {"node_id": nid, "name": "F"}, future)])
        stamp = s.get("node", nid)["modified_at"]
        assert before <= stamp <= utc_now()

        # Edits made directly on the server (TUI) keep using the server clock.
        before = utc_now()
        ops.rename_node(s, nid, "Local")
        assert before <= s.get("node", nid)["modified_at"] <= utc_now()
    finally:
        s.close()


def test_push_reports_stale_base_when_another_writer_changed_the_db(tmp_path):
    """A client's ops made against an older sync position than the server's
    (another device or the TUI changed it since) get stale_base, so the client
    pulls full state instead of a delta."""
    s = Store.open(tmp_path / "stale.db")
    try:
        a = ops.create_node(s, "A")
        base = s.sync_seq()
        r = S.apply_sync_ops(s, "c1", [_op("x", "node.rename", {"node_id": a, "name": "B"},
                                           "2026-01-01T00:00:01Z")], base_seq=base)
        assert r["stale_base"] is False               # only our own change since base
        ops.create_node(s, "From the TUI")             # another writer
        r = S.apply_sync_ops(s, "c1", [_op("y", "node.rename", {"node_id": a, "name": "C"},
                                           "2026-01-01T00:00:02Z")], base_seq=r["seq"])
        assert r["stale_base"] is True
        r = S.apply_sync_ops(s, "c1", [_op("z", "node.rename", {"node_id": a, "name": "D"},
                                           "2026-01-01T00:00:03Z")])
        assert r["stale_base"] is False                # no base_seq: not reported
    finally:
        s.close()


def test_schema_v7_pinned_saved_searches_migrate_and_sync(tmp_path):
    """Schema 7 adds saved_search.pinned (default 0); pins sync via saved_search.pin."""
    p = tmp_path / "v6.db"
    s = Store.open(p)
    sid = ops.save_search(s, "Todo", "#todo")
    s.close()
    # make it a v6 file without the column
    c = sqlite3.connect(p)
    c.execute("ALTER TABLE saved_search DROP COLUMN pinned")
    c.execute("UPDATE meta SET value = '6' WHERE key = 'schema_version'")
    c.commit()
    c.close()
    s = Store.open(p)
    try:
        assert s.scalar("SELECT value FROM meta WHERE key = 'schema_version'") == str(SCHEMA_VERSION)
        assert s.get("saved_search", sid)["pinned"] == 0
        r = S.apply_sync_ops(s, "c1", [_op("p1", "saved_search.pin", {"search_id": sid, "pinned": True},
                                           "2030-01-01T00:00:01Z")])
        assert r["results"][0]["status"] == "applied"
        assert s.get("saved_search", sid)["pinned"] == 1
        # an older pin/unpin loses to the newer one (last write wins)
        r = S.apply_sync_ops(s, "c2", [_op("p2", "saved_search.pin", {"search_id": sid, "pinned": False},
                                           "2029-01-01T00:00:01Z")])
        assert r["results"][0]["status"] == "lww_skipped"
        assert s.get("saved_search", sid)["pinned"] == 1
        ops.set_search_pinned(s, sid, False)
        assert s.get("saved_search", sid)["pinned"] == 0
        s.undo()
        assert s.get("saved_search", sid)["pinned"] == 1
    finally:
        s.close()


def test_schema_v14_saved_search_view_mode_migrate_and_sync(tmp_path):
    """Schema 14 adds saved_search.view_mode (default 'list'); changes sync via saved_search.view_mode."""
    p = tmp_path / "v13.db"
    s = Store.open(p)
    sid = ops.save_search(s, "Todo", "#todo")
    s.close()
    # make it a v13 file without the column
    c = sqlite3.connect(p)
    c.execute("ALTER TABLE saved_search DROP COLUMN view_mode")
    c.execute("UPDATE meta SET value = '13' WHERE key = 'schema_version'")
    c.commit()
    c.close()
    s = Store.open(p)
    try:
        assert s.scalar("SELECT value FROM meta WHERE key = 'schema_version'") == str(SCHEMA_VERSION)
        assert s.get("saved_search", sid)["view_mode"] == "list"
        r = S.apply_sync_ops(s, "c1", [_op("v1", "saved_search.view_mode",
                                           {"search_id": sid, "view_mode": "tree"},
                                           "2030-01-01T00:00:01Z")])
        assert r["results"][0]["status"] == "applied"
        assert s.get("saved_search", sid)["view_mode"] == "tree"
        # stale update loses (LWW)
        r = S.apply_sync_ops(s, "c2", [_op("v2", "saved_search.view_mode",
                                           {"search_id": sid, "view_mode": "list"},
                                           "2029-01-01T00:00:01Z")])
        assert r["results"][0]["status"] == "lww_skipped"
        assert s.get("saved_search", sid)["view_mode"] == "tree"
        # invalid view_mode is rejected
        r = S.apply_sync_ops(s, "c1", [_op("v3", "saved_search.view_mode",
                                           {"search_id": sid, "view_mode": "bogus"},
                                           "2030-01-01T00:00:02Z")])
        assert r["results"][0]["status"] == "error"
        assert s.get("saved_search", sid)["view_mode"] == "tree"
        # saved_search.save with view_mode='tree'
        r = S.apply_sync_ops(s, "c1", [_op("v4", "saved_search.save",
                                           {"temp_id": -5, "name": "Projects", "query": "#proj", "view_mode": "tree"},
                                           "2030-01-01T00:00:03Z")])
        assert r["results"][0]["status"] == "applied"
        sid2 = r["results"][0]["id"]
        assert s.get("saved_search", sid2)["view_mode"] == "tree"
        # local set + undo
        ops.set_search_view_mode(s, sid, "list")
        assert s.get("saved_search", sid)["view_mode"] == "list"
        s.undo()
        assert s.get("saved_search", sid)["view_mode"] == "tree"
    finally:
        s.close()


def test_node_favourite_v14_migration_and_offline_toggle_order(tmp_path):
    path = tmp_path / "favourites.db"
    store = Store.open(path)
    nid = ops.create_node(store, "Inbox")
    store.conn.execute("ALTER TABLE node DROP COLUMN favourite")
    store.conn.execute("UPDATE meta SET value = '14' WHERE key = 'schema_version'")
    store.close()

    ro = Store.open(path, readonly=True)
    try:
        assert ro.index.get(nid).name == "Inbox"
    finally:
        ro.close()

    store = Store.open(path)
    try:
        assert store.get("node", nid)["favourite"] == 0
        ops.set_node_favourite(store, nid, True)
        store.undo()
        assert store.get("node", nid)["favourite"] == 0
        store.redo()
        assert store.get("node", nid)["favourite"] == 1

        for client, value, year in [("newer", True, 2032), ("older", False, 2031)]:
            op = _op(client, "node.set_favourite", {"node_id": nid, "favourite": value},
                     f"{year}-01-01T00:00:00Z")
            S.apply_sync_ops(store, client, [op])
        assert store.get("node", nid)["favourite"] == 1
    finally:
        store.close()


def test_pull_outside_retained_history_requires_full_snapshot(store, monkeypatch):
    ops.create_node(store, "Before pruning")
    since = store.sync_seq()
    ops.create_node(store, "Still in log")
    # Simulate a client ahead of a restored backup and a client starting at
    # zero after the first part of the change log has been pruned.
    assert S.get_changes_since(store, store.sync_seq() + 1)["full"]
    monkeypatch.setattr("treenode.core.store.MAX_SYNC_LOG", 500 - since)
    store._maybe_prune_sync(500)
    assert S.get_changes_since(store, 0)["full"]
    assert not S.get_changes_since(store, since)["full"]


def test_push_detects_rewound_base_before_batch_catches_up(store):
    # A restored backup can have the original UUID but fewer changes. A new
    # push can fill the gap before the following pull sees the old cursor.
    future = store.sync_seq() + 1
    batch = [_op("1", "node.create", {"name": "After restore"}, "2030-01-01T00:00:00Z")]
    result = S.apply_sync_ops(store, "client", batch, base_seq=future)
    assert result["seq"] >= future
    assert result["stale_base"]
    assert S.apply_sync_ops(store, "client", batch, base_seq=future)["stale_base"]


def test_failed_subtree_cannot_redirect_later_edits_in_same_batch(store):
    parent = ops.create_node(store, "Parent")
    ts = "2030-01-01T00:00:00Z"
    batch = [
        _op("1", "node.create", {"name": "Before", "temp_id": -1}, ts),
        _op("2", "node.edit_subtree", {"creates": [
            {"parent_id": parent, "name": "Rolled back", "temp_id": -2},
            {"parent_id": parent, "name": "", "temp_id": -3},
        ]}, ts),
        _op("3", "node.create", {"name": "Unrelated", "temp_id": -4}, ts),
        _op("4", "node.rename", {"node_id": -2, "name": "Wrong target"}, ts),
    ]
    result = S.apply_sync_ops(store, "offline", batch)
    assert [r["status"] for r in result["results"]] == ["applied", "error", "applied", "error"]
    assert set(result["id_map"]["node"]) == {"-1", "-4"}
    assert store.get("node", result["id_map"]["node"]["-4"])["name"] == "Unrelated"
    assert S.apply_sync_ops(store, "offline", batch)["id_map"] == result["id_map"]


@pytest.mark.parametrize("kind", ["node.create", "undo", "db_snapshot.create"])
def test_sync_receipt_and_edit_commit_together(store, monkeypatch, kind):
    ops.create_node(store, "Starting node")
    before = S.get_full_snapshot(store) | {"now": None}
    batch = [_op("one", kind, {"name": "Only once", "temp_id": -1}, "2030-01-01T00:00:00Z")]

    def fail_receipt(*args):
        raise OSError("interrupted before receipt")

    with monkeypatch.context() as patch:
        patch.setattr(S, "_save_client_op", fail_receipt)
        with pytest.raises(OSError):
            S.apply_sync_ops(store, "desktop", batch)
    assert not store.conn.in_transaction
    assert S.get_full_snapshot(store) | {"now": None} == before
    assert store.scalar("SELECT count(*) FROM sync_id_map") == 0
    assert C.check(store) == []

    first = S.apply_sync_ops(store, "desktop", batch)
    retry = S.apply_sync_ops(store, "desktop", batch)
    assert retry["results"][0]["duplicate"]
    assert first["seq"] == retry["seq"]
    assert first["id_map"] == retry["id_map"]


def test_pull_falls_back_to_full_when_history_has_an_interior_gap(store):
    nid = ops.create_node(store, "Original")
    since = store.sync_seq()
    ops.rename_node(store, nid, "First")
    missing = store.sync_seq()
    ops.rename_node(store, nid, "Second")
    ops.rename_node(store, nid, "Third")
    # Model a damaged change log without touching the authoritative rows.
    store.conn.execute("DELETE FROM sync_change WHERE seq = ?", (missing + 1,))
    reply = S.get_changes_since(store, since)
    assert reply["full"] is True
    assert reply["tables"]["node"][0]["name"] == "Third"


def test_identical_writes_and_absent_deletes_still_win_and_reach_replicas(store):
    nid = ops.create_node(store, "Name", notes="Notes")
    did = ops.add_field_def(store, "node", nid, "Count", Kind.INTEGER)
    empty = ops.add_field_def(store, "node", nid, "Empty", Kind.INTEGER)
    ops.set_field_value(store, nid, did, "12")
    ops.add_manual_tags(store, [nid], ["keep"])
    before = S.get_full_snapshot(store)
    latest = "2032-01-01T00:00:00Z"
    edits = [
        ("node.rename", {"name": "Name"}, {"name": "Stale"}),
        ("node.set_notes", {"notes": "Notes"}, {"notes": "Old"}),
        ("node.set_favourite", {"favourite": False}, {"favourite": True}),
        ("field_value.set", {"def_id": did, "value": "12"}, {"def_id": did, "value": "3"}),
        ("node.set_tags", {"add": ["keep"]}, {"remove": ["keep"]}),
    ]
    newer = [_op(str(i), kind, {"node_id": nid, **new}, latest) for i, (kind, new, _) in enumerate(edits)]
    older = [_op(str(i), kind, {"node_id": nid, **old}, "2031-01-01T00:00:00Z")
             for i, (kind, _, old) in enumerate(edits)]
    newer += [
        _op("clear", "field_value.clear", {"node_id": nid, "def_id": empty}, latest),
        _op("untag", "node.bulk_tags", {"ids": [nid], "remove": ["gone"]}, latest),
    ]
    older += [
        _op("set", "field_value.set", {"node_id": nid, "def_id": empty, "value": "7"}, "2031-01-01T00:00:00Z"),
        _op("tag", "node.bulk_tags", {"ids": [nid], "add": ["gone"]}, "2031-01-01T00:00:00Z"),
    ]
    S.apply_sync_ops(store, "newer", newer)
    result = S.apply_sync_ops(store, "older", older)
    assert all(r["status"] == "lww_skipped" for r in result["results"]), result
    after = S.get_full_snapshot(store)
    assert after["tables"] == before["tables"]
    assert after["undo_history"] == before["undo_history"]
    delta = S.get_changes_since(store, before["seq"])
    assert not delta["full"]
    assert before["lww"] | delta["lww"] == after["lww"]
    assert delta["lww"][f"node:{nid}:favourite"][1] == "newer"


@pytest.mark.parametrize("kind", ["bookmark.add", "bookmark.set_letter"])
def test_older_bookmark_assignment_cannot_displace_newer_shortcut(store, kind):
    a = ops.create_node(store, "A")
    b = ops.create_node(store, "B")
    old = ops.set_bookmark(store, a)
    owner = ops.set_bookmark(store, b)
    S.apply_sync_ops(store, "new", [_op("1", "bookmark.set_letter", {
        "bookmark_id": owner, "letter": "x",
    }, "2032-01-01T00:00:00Z")])
    result = S.apply_sync_ops(store, "old", [_op("1", kind, {
        "node_id": a, "bookmark_id": old, "letter": "x",
    }, "2031-01-01T00:00:00Z")])
    assert result["results"][0]["status"] == "lww_skipped"
    assert store.get("bookmark", owner)["letter"] == "x"
    assert store.get("bookmark", old)["letter"] is None


def test_saved_search_rename_only_and_sheet_update_on_deleted_field(store):
    tid = ops.create_type(store, "Widget")
    sid = ops.save_search(store, "MyWidgets", "type:Widget")
    ops.delete_type(store, tid)

    # Renaming a saved search whose stored query references a deleted type must succeed.
    res = S.apply_sync_ops(store, "c1", [_op("1", "saved_search.update", {
        "search_id": sid, "name": "OldWidgets", "query": "type:Widget", "rename_only": True,
    }, "2032-01-01T00:00:00Z")])
    assert res["results"][0]["status"] == "applied"
    assert store.get("saved_search", sid)["name"] == "OldWidgets"

    # sheet.update targeting a deleted field_def must return lww_skipped cleanly.
    nid = ops.create_node(store, "SheetHost")
    did = ops.add_field_def(store, "node", nid, "Grid", Kind.SPREADSHEET)
    ops.delete_field_def(store, did)
    res2 = S.apply_sync_ops(store, "c1", [_op("2", "sheet.update", {
        "node_id": nid, "def_id": did, "sheet_json": '{"v":1,"cells":{"A1":"1"}}',
    }, "2032-01-01T00:00:01Z")])
    assert res2["results"][0]["status"] == "lww_skipped"


def test_planner_session_strips_unmapped_temp_ids_on_server(store):
    res = S.apply_sync_ops(store, "c1", [_op("1", "planner_state.set_session", {
        "profile_id": 1,
        "session": {
            "order": ["ctx:-99", "ctx:5"],
            "visits": {
                "ctx:-99": {"item_ids": ["node:-10"], "exhausted_ids": []},
                "ctx:5": {"item_ids": ["node:-10", "node:2"], "exhausted_ids": []},
            },
            "assignments": {"node:-10": "Shop", "node:2": "Shop"},
            "pinned_places": [],
            "legs_done": {"-10": 1, "2": 1},
            "paused_nodes": [-10, 2],
            "dismissed": {"-10": "fp1", "2": "fp2"},
        },
    }, "2032-01-01T00:00:00Z")])
    assert res["results"][0]["status"] == "applied"
    row = store.get("planner_state", {"key": "session:1"})
    assert row is not None
    stored = json.loads(row["value_json"])
    assert stored["order"] == ["ctx:5"]
    assert "ctx:-99" not in stored["visits"]
    assert stored["visits"]["ctx:5"]["item_ids"] == ["node:2"]
    assert stored["assignments"] == {"node:2": "Shop"}
    assert stored["legs_done"] == {"2": 1}
    assert stored["paused_nodes"] == [2]
    assert stored["dismissed"] == {"2": "fp2"}


def test_field_def_add_and_move_do_not_bind_temp_id_to_inherited_or_existing_field(store):
    t = ops.create_type(store, "Task")
    t_def = ops.add_field_def(store, "type", t, "Priority", Kind.STRING)
    src = ops.create_node(store, "Src", type_id=1)
    dst = ops.create_node(store, "Dst", type_id=t)

    # S13: offline ad-hoc field_def.add colliding with inherited type field must not
    # bind temp_id -> t_def, so a follow-up delete(-10) cannot delete the global type field.
    res = S.apply_sync_ops(store, "c1", [
        _op("a1", "field_def.add", {
            "temp_id": -10, "owner_kind": "node", "owner_id": dst,
            "name": "Priority", "kind": "string",
        }, "2032-01-01T00:00:01Z"),
        _op("a2", "field_def.delete", {"def_id": -10}, "2032-01-01T00:00:02Z"),
    ])
    assert res["results"][0]["status"] == "lww_skipped"
    assert res["results"][1]["status"] == "error"
    assert "-10" not in res["id_map"].get("field_def", {})
    assert store.get("field_def", t_def) is not None

    # S13: field_def.move_to_node reusing inherited type field on dst must not bind temp_id -> t_def.
    adhoc = ops.add_field_def(store, "node", src, "Priority", Kind.STRING)
    ops.set_field_value(store, src, adhoc, "high")
    res2 = S.apply_sync_ops(store, "c2", [
        _op("m1", "field_def.move_to_node", {
            "src_node_id": src, "def_id": adhoc, "dst_node_id": dst, "temp_id": -20,
        }, "2032-01-01T00:00:03Z"),
        _op("m2", "field_def.delete", {"def_id": -20}, "2032-01-01T00:00:04Z"),
    ])
    assert res2["results"][0]["status"] == "applied"
    assert res2["results"][1]["status"] == "error"
    assert "-20" not in res2["id_map"].get("field_def", {})
    assert store.get("field_def", t_def) is not None


def test_clone_fill_series_and_fork_refuse_misbound_temp_ids_on_divergent_source(store):
    a = ops.create_node(store, "A")
    b = ops.create_node(store, "B")
    ops.trash_nodes(store, [a])

    # S14: A was trashed concurrently; cloning [a, b] creates only 1 root (B's clone).
    # Fallback temp_ids=[-10, -11] must NOT bind -10 (A's clone) to B's clone!
    res = S.apply_sync_ops(store, "c1", [
        _op("cl1", "node.clone", {
            "ids": [a, b], "parent_id": None, "position": 0, "deep": True,
            "temp_ids": [-10, -11],
        }, "2032-01-01T00:00:01Z"),
        _op("cl2", "node.rename", {"node_id": -10, "name": "Wrong"}, "2032-01-01T00:00:02Z"),
    ])
    assert res["results"][0]["status"] == "applied"
    assert "-10" not in res["id_map"].get("node", {})
    assert res["results"][1]["status"] == "error"
    b_clone_id = res["results"][0]["ids"][0]
    assert store.get("node", b_clone_id)["name"] == "B"

    # S14: Equal-count child swap detected by clone_digest / carry_digest / fork_digest.
    parent = ops.create_node(store, "Parent")
    ops.create_node(store, "ReplacedChild", parent_id=parent)
    res_swap = S.apply_sync_ops(store, "c2", [
        _op("cl3", "node.clone", {
            "ids": [parent], "parent_id": None, "position": 0, "deep": True,
            "temp_ids": [-30], "temp_node_ids": [-30, -31], "clone_digest": "0" * 64,
        }, "2032-01-01T00:00:03Z"),
    ])
    assert res_swap["results"][0]["status"] == "applied"
    assert "-31" not in res_swap["id_map"].get("node", {})
    assert "-30" in res_swap["id_map"].get("node", {})

    # S14: fill_series with stale carry_digest skips carry_temp_ids mapping.
    day1 = ops.create_node(store, "Day 1")
    c_child = ops.create_node(store, "Task B", parent_id=day1)
    c_def = ops.add_field_def(store, "node", c_child, "completed", Kind.CHECKBOX)
    ops.set_field_value(store, c_child, c_def, "false")
    res_fs = S.apply_sync_ops(store, "c3", [
        _op("fs1", "node.fill_series", {
            "names": ["Day 2"], "parent_id": None, "position": 0, "type_id": 1,
            "temp_ids": [-40], "carry_from_id": day1, "carry_mode": "copy",
            "carry_temp_ids": [-41], "carry_def_temp_ids": [-42],
            "carry_digest": "f" * 64,
        }, "2032-01-01T00:00:04Z"),
    ])
    assert res_fs["results"][0]["status"] == "applied"
    assert "-40" in res_fs["id_map"].get("node", {})
    assert "-41" not in res_fs["id_map"].get("node", {})
    assert "-42" not in res_fs["id_map"].get("field_def", {})


def test_field_def_kind_change_remaps_existing_field_values_and_import_text_wikilinks(store):
    host = ops.create_node(store, "Host")
    link_def = ops.add_field_def(store, "node", host, "Ref", Kind.STRING)
    text_def = ops.add_field_def(store, "node", host, "Body", Kind.STRING)

    # S15: Offline client creates node -1, writes "-1" and "[[ #-1 \| Alias ]]" into string
    # fields, then converts them to node_link / text, plus imports an outline with [[#-1]].
    res = S.apply_sync_ops(store, "c1", [
        _op("1", "node.create", {"temp_id": -1, "name": "Target", "parent_id": None}, "2032-01-01T00:00:01Z"),
        _op("2", "field_value.set", {"node_id": host, "def_id": link_def, "value": "-1"}, "2032-01-01T00:00:02Z"),
        _op("3", "field_value.set", {"node_id": host, "def_id": text_def, "value": r"See [[ #-1 \| Alias ]]"}, "2032-01-01T00:00:03Z"),
        _op("4", "field_def.update", {"def_id": link_def, "kind": "node_link"}, "2032-01-01T00:00:04Z"),
        _op("5", "field_def.update", {"def_id": text_def, "kind": "text"}, "2032-01-01T00:00:05Z"),
        _op("6", "node.import_text", {
            "fmt": "md", "parent_id": None, "text": "# Imported\nLink [[#-1|go]] and [[ #-1 ]]\n",
        }, "2032-01-01T00:00:06Z"),
    ])
    assert all(r["status"] == "applied" for r in res["results"])
    real_id = res["id_map"]["node"]["-1"]
    fv_link = store.get("field_value", {"node_id": host, "field_def_id": link_def})
    assert fv_link["value_text"] == str(real_id)
    assert fv_link["value_num"] == real_id
    fv_text = store.get("field_value", {"node_id": host, "field_def_id": text_def})
    assert fv_text["value_text"] == rf"See [[ #{real_id} \| Alias ]]"
    imp_id = res["results"][5]["ids"][0]
    assert store.get("node", imp_id)["notes"] == f"Link [[#{real_id}|go]] and [[ #{real_id} ]]"


def test_trash_empty_lww_and_server_lww_guards(store):
    old_n = ops.create_node(store, "OldTrash")
    new_n = ops.create_node(store, "NewTrash")
    # Trash old_n at T1, new_n at T3.
    S.apply_sync_ops(store, "c1", [_op("t1", "node.trash", {"ids": [old_n]}, "2032-01-01T00:00:01Z")])
    S.apply_sync_ops(store, "c2", [_op("t3", "node.trash", {"ids": [new_n]}, "2032-01-01T00:00:03Z")])
    # S16: trash.empty at T2 purges old_n but MUST NOT purge new_n (trashed at T3 > T2).
    res = S.apply_sync_ops(store, "c1", [_op("e2", "trash.empty", {}, "2032-01-01T00:00:02Z")])
    assert res["results"][0]["status"] == "applied"
    assert res["results"][0]["purged"] == 1
    assert store.get("node", old_n) is None
    assert store.get("node", new_n) is not None

    # S16: Duplicate node.trash at T5 claims LWW so an older node.restore at T4 cannot undo it.
    res_dup = S.apply_sync_ops(store, "c3", [_op("t5", "node.trash", {"ids": [new_n]}, "2032-01-01T00:00:05Z")])
    assert res_dup["results"][0]["status"] == "applied"
    res_old_restore = S.apply_sync_ops(store, "c4", [_op("r4", "node.restore", {"ids": [new_n]}, "2032-01-01T00:00:04Z")])
    assert res_old_restore["results"][0]["status"] == "lww_skipped"
    assert store.get("node", new_n)["deleted_at"] is not None

    # S16: type.delete respects LWW against newer type.rename.
    tid = ops.create_type(store, "TempType")
    S.apply_sync_ops(store, "c1", [_op("tr5", "type.rename", {"type_id": tid, "name": "Kept"}, "2032-01-01T00:00:05Z")])
    res_td = S.apply_sync_ops(store, "c2", [_op("td4", "type.delete", {"type_id": tid}, "2032-01-01T00:00:04Z")])
    assert res_td["results"][0]["status"] == "lww_skipped"
    assert store.get("type", tid)["name"] == "Kept"

    # S16: field_def.override respects LWW on existing override.
    sub = ops.create_type(store, "Sub", parent_id=tid)
    base_d = ops.add_field_def(store, "type", tid, "Score", Kind.INTEGER)
    S.apply_sync_ops(store, "c1", [_op("ov5", "field_def.override", {
        "type_id": sub, "base_def_id": base_d, "default_value": "5",
    }, "2032-01-01T00:00:05Z")])
    res_ov4 = S.apply_sync_ops(store, "c2", [_op("ov4", "field_def.override", {
        "type_id": sub, "base_def_id": base_d, "reset": True,
    }, "2032-01-01T00:00:04Z")])
    assert res_ov4["results"][0]["status"] == "lww_skipped"
    assert store.read_one(
        "SELECT default_value FROM field_def WHERE owner_id = ? AND overrides_def_id = ?", (sub, base_d)
    )["default_value"] == "5"

    # S16: stale node.move with explicit position does not clobber newer node.shift.
    p = ops.create_node(store, "P")
    n1 = ops.create_node(store, "N1", parent_id=p)
    n2 = ops.create_node(store, "N2", parent_id=p)
    S.apply_sync_ops(store, "c1", [_op("sh5", "node.shift", {"ids": [n1], "delta": 1}, "2032-01-01T00:00:05Z")])
    res_mv4 = S.apply_sync_ops(store, "c2", [_op("mv4", "node.move", {
        "ids": [n1], "parent_id": p, "position": 0,
    }, "2032-01-01T00:00:04Z")])
    assert res_mv4["results"][0]["status"] == "lww_skipped"
    assert store.index.children(p) == [n2, n1]

    # S16: tx.replay pure reorder undo respects node:position LWW.
    res_rep = S.apply_sync_ops(store, "c2", [_op("rp4", "tx.replay", {
        "label": "Undo shift", "reverse": True,
        "ops": [{"t": "node", "op": "u", "pk": {"id": n1}, "old": {"position": 0}, "new": {"position": 1}}],
    }, "2032-01-01T00:00:04Z")])
    assert res_rep["results"][0]["status"] == "lww_skipped"


def test_stale_base_flags_same_client_id_concurrent_push(store):
    base = store.sync_seq()
    r1 = S.apply_sync_ops(store, "shared-tab-id", [
        _op("tab1-op", "node.create", {"temp_id": -1, "name": "FromTab1"}, "2032-01-01T00:00:01Z"),
    ], base_seq=base)
    assert r1["stale_base"] is False
    # S18: Second tab sharing the same client_id pushes against the same old base_seq.
    r2 = S.apply_sync_ops(store, "shared-tab-id", [
        _op("tab2-op", "node.create", {"temp_id": -10, "name": "FromTab2"}, "2032-01-01T00:00:02Z"),
    ], base_seq=base)
    assert r2["stale_base"] is True


def test_turkish_dotted_i_tag_sync_roundtrip(store):
    from treenode.core.tags import normalize_tag, parse_tags

    # S20: 'İ'.lower() == 'i\u0307' must be idempotent through normalize_tag & sync push.
    norm = normalize_tag("#İstanbul")
    assert normalize_tag(norm) == norm
    assert parse_tags("Trip to #İstanbul and #" + norm) == [norm]
    nid = ops.create_node(store, "Trip")
    res = S.apply_sync_ops(store, "c1", [
        _op("ti1", "node.set_tags", {"node_id": nid, "add": [norm]}, "2032-01-01T00:00:01Z"),
    ])
    assert res["results"][0]["status"] == "applied"
    assert norm in ops.effective_tags(store, nid)


def test_default_currency_propagates_across_sync_ops_and_csv_node_link_name(store):
    # S21: Non-AUD default_currency propagates through node.change_type, field_def.override,
    # field_def.promote, type.move, node_snapshot.restore, and CSV node.import_text.
    target = ops.create_node(store, "LinkTarget")
    t = ops.create_type(store, "Expense")
    ops.add_field_def(store, "type", t, "Price", Kind.CURRENCY, default_currency="USD")
    ops.add_field_def(store, "type", t, "Ref", Kind.NODE_LINK)
    n = ops.create_node(store, "Item")
    raw_d = ops.add_field_def(store, "node", n, "Price", Kind.STRING)
    ops.set_field_value(store, n, raw_d, "42")

    res = S.apply_sync_ops(store, "c1", [
        _op("dc1", "node.change_type", {
            "ids": [n], "type_id": t, "default_currency": "EUR",
        }, "2032-01-01T00:00:01Z"),
        _op("dc2", "node.import_text", {
            "fmt": "csv", "parent_id": None, "default_currency": "GBP",
            "text": "name,type,Price,Ref\nRow1,Expense,19.50,LinkTarget\n",
        }, "2032-01-01T00:00:02Z"),
    ], default_currency="AUD")
    assert all(r["status"] == "applied" for r in res["results"])
    price_def = next(d for d in ops.node_fields(store, n) if d.name == "Price")
    assert store.get("field_value", {"node_id": n, "field_def_id": price_def.id})["currency_code"] == "EUR"
    imp_id = res["results"][1]["ids"][0]
    assert store.get("field_value", {"node_id": imp_id, "field_def_id": price_def.id})["currency_code"] == "GBP"
    ref_def = next(d for d in ops.node_fields(store, imp_id) if d.name == "Ref")
    assert store.get("field_value", {"node_id": imp_id, "field_def_id": ref_def.id})["value_num"] == target


# =============================================================================
# S22–S25 (v0.1.52)
# =============================================================================

_S22 = [f"2033-01-01T00:00:0{i}Z" for i in range(6)]


def _manual_tags(store, nid):
    return sorted(r["tag"] for r in store.read(
        "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual'", (nid,)))


def test_stale_tag_rename_and_sort_keep_newer_edits(store):
    """S22: an offline tag.rename or node.sort replayed after another writer's
    later edit must not rewrite that edit (both ops had no LWW check)."""
    a = ops.create_node(store, "A")
    x = ops.create_node(store, "X")
    y = ops.create_node(store, "Y #foo")
    S.apply_sync_ops(store, "c0", [_op("a1", "node.set_tags", {"node_id": a, "add": ["foo"]}, _S22[1])])
    # Another writer tags X and retypes Y's name after the rename was made.
    S.apply_sync_ops(store, "c2", [
        _op("x3", "node.set_tags", {"node_id": x, "add": ["foo"]}, _S22[3]),
        _op("y3", "node.rename", {"node_id": y, "name": "Y #foo again"}, _S22[3]),
    ])
    res = S.apply_sync_ops(store, "c1", [_op("r2", "tag.rename", {"old": "foo", "new": "bar"}, _S22[2])])
    assert res["results"][0]["status"] == "applied"
    assert _manual_tags(store, a) == ["bar"]
    assert _manual_tags(store, x) == ["foo"]
    assert store.get("node", y)["name"] == "Y #foo again"

    # A rename that wins nowhere is reported as superseded.
    res = S.apply_sync_ops(store, "c1", [_op("r0", "tag.rename", {"old": "foo", "new": "baz"}, _S22[0])])
    assert res["results"][0]["status"] == "lww_skipped"
    assert _manual_tags(store, x) == ["foo"]

    # Sort made offline at T2; another writer put C first at T3.
    p = ops.create_node(store, "P")
    b = ops.create_node(store, "B", parent_id=p)
    a2 = ops.create_node(store, "A", parent_id=p)
    c = ops.create_node(store, "C", parent_id=p)
    S.apply_sync_ops(store, "c2", [_op("m3", "node.move", {"ids": [c], "parent_id": p, "position": 0}, "2040-01-01T00:00:03Z")])
    res = S.apply_sync_ops(store, "c1", [_op("s2", "node.sort", {"parent_id": p, "key": "name"}, "2040-01-01T00:00:02Z")])
    assert res["results"][0]["status"] == "lww_skipped"
    assert store.index.children(p) == [c, b, a2]
    # A newer sort still applies.
    res = S.apply_sync_ops(store, "c1", [_op("s4", "node.sort", {"parent_id": p, "key": "name"}, "2040-01-01T00:00:04Z")])
    assert res["results"][0]["status"] == "applied"
    assert store.index.children(p) == [a2, b, c]


def test_stale_field_promote_is_skipped(store):
    """S22: promoting an ad-hoc field after another writer renamed it."""
    tid = ops.create_type(store, "Task")
    n = ops.create_node(store, "N", type_id=tid)
    did = ops.add_field_def(store, "node", n, "Score", Kind.INTEGER)
    S.apply_sync_ops(store, "c2", [_op("u3", "field_def.update", {"def_id": did, "name": "Points"}, "2040-01-01T00:00:03Z")])
    res = S.apply_sync_ops(store, "c1", [_op("p2", "field_def.promote", {
        "adhoc_def_id": did, "type_id": tid, "temp_id": -1,
    }, "2040-01-01T00:00:02Z")])
    assert res["results"][0]["status"] == "lww_skipped"
    assert not res["id_map"]
    assert T.own_field_defs(store, "type", tid) == []


def test_malformed_op_is_an_op_error_not_a_failed_push(store):
    """S23: a payload that raised a non-domain exception (missing ID, null
    delta, non-numeric position) made the whole push fail with HTTP 500, so
    the client retried the same batch forever and later edits never synced."""
    n = ops.create_node(store, "N")
    res = S.apply_sync_ops(store, "c1", [
        _op("b1", "node.rename", {"name": "no id"}, _S22[1]),
        _op("b2", "node.shift", {"ids": [n], "delta": None}, _S22[2]),
        _op("b3", "node.create", {"name": "Y", "position": "top"}, _S22[2]),
        _op("ok", "node.rename", {"node_id": n, "name": "Renamed"}, _S22[3]),
    ])
    assert [r["status"] for r in res["results"]] == ["error", "error", "error", "applied"]
    assert store.get("node", n)["name"] == "Renamed"
    assert store.scalar("SELECT COUNT(*) FROM node WHERE name = 'Y'") == 0
    # The receipt is saved: a retry returns the same error without re-running it.
    again = S.apply_sync_ops(store, "c1", [_op("b1", "node.rename", {"name": "no id"}, _S22[1])])
    assert again["results"][0]["status"] == "error" and again["results"][0]["duplicate"]

    client = TestClient(create_app(store))
    r = client.post("/api/sync/push", headers=API_HDR, json={"client_id": "c9", "ops": [
        _op("w1", "node.set_notes", {"notes": "no id"}, _S22[4]),
        _op("w2", "node.set_notes", {"node_id": n, "notes": "kept"}, _S22[5]),
    ]})
    assert r.status_code == 200
    assert [x["status"] for x in r.json()["results"]] == ["error", "applied"]
    assert store.get("node", n)["notes"] == "kept"


def test_create_merged_by_name_cannot_rename_or_delete_other_writers_row(store):
    """S24: type.create and planner_profile.create merge into an existing row
    with the same name and bind the temp ID to it. A queued rename or delete of
    the client's own new row then renamed or deleted the other writer's row."""
    tid = ops.create_type(store, "Task")
    owned = ops.create_node(store, "Owned", type_id=tid)
    pid = ops.create_planner_profile(store, "Work")
    res = S.apply_sync_ops(store, "c1", [
        _op("tc", "type.create", {"temp_id": -1, "name": "task"}, _S22[1]),
        _op("nc", "node.create", {"temp_id": -2, "name": "Mine", "type_id": -1}, _S22[2]),
        _op("tr", "type.rename", {"type_id": -1, "name": "Chore"}, _S22[3]),
        _op("td", "type.delete", {"type_id": -1}, _S22[4]),
        _op("pc", "planner_profile.create", {"temp_id": -3, "name": "work"}, _S22[1]),
        _op("pr", "planner_profile.rename", {"profile_id": -3, "name": "Home"}, _S22[2]),
        _op("pd", "planner_profile.delete", {"profile_id": -3}, _S22[3]),
    ])
    assert [r["status"] for r in res["results"]] == [
        "applied", "applied", "lww_skipped", "lww_skipped", "applied", "lww_skipped", "lww_skipped",
    ]
    # References to the merged row still resolve to it.
    assert res["id_map"]["type"] == {"-1": tid}
    assert res["id_map"]["planner_profile"] == {"-3": pid}
    assert "type:adopted" not in res["id_map"]
    mine = res["id_map"]["node"]["-2"]
    assert store.get("node", mine)["type_id"] == tid
    assert store.get("type", tid)["name"] == "Task"
    assert store.get("node", owned)["type_id"] == tid
    assert store.get("planner_profile", pid)["name"] == "Work"

    # The marker persists for later batches from the same client.
    res = S.apply_sync_ops(store, "c1", [_op("td2", "type.delete", {"type_id": -1}, _S22[5])])
    assert res["results"][0]["status"] == "lww_skipped"
    # A type the client really created can still be deleted by its temp ID.
    res = S.apply_sync_ops(store, "c1", [
        _op("tc3", "type.create", {"temp_id": -9, "name": "Fresh"}, _S22[1]),
        _op("td3", "type.delete", {"type_id": -9}, _S22[2]),
    ])
    assert [r["status"] for r in res["results"]] == ["applied", "applied"]
    assert store.scalar("SELECT COUNT(*) FROM type WHERE name = 'Fresh'") == 0


# =============================================================================
# S25–S26 (v0.1.53)
# =============================================================================

_S25 = [f"2034-01-01T00:00:0{i}Z" for i in range(8)]


def test_indent_replays_under_the_parent_the_client_chose(store, tmp_path):
    """S25: node.indent means "under the previous sibling". Replayed after
    another writer inserted a sibling in between, it put the node under the
    other writer's new node. Clients now send the parent they chose."""
    p = ops.create_node(store, "P")
    a = ops.create_node(store, "A", parent_id=p)
    b = ops.create_node(store, "B", parent_id=p)
    c = ops.create_node(store, "C", parent_id=p)
    r = S.apply_sync_ops(store, "c2", [_op("x", "node.create", {
        "temp_id": -1, "name": "X", "parent_id": p, "position": 1,
    }, _S25[3])])
    x = r["id_map"]["node"]["-1"]
    res = S.apply_sync_ops(store, "c1", [_op("i", "node.indent", {
        "ids": [b, c], "parent_ids": [a, a],
    }, _S25[2])])
    assert res["results"][0]["status"] == "applied"
    assert store.index.children(a) == [b, c]
    assert store.index.children(p) == [a, x]

    # The chosen parent is gone: the node stays where it is.
    d = ops.create_node(store, "D", parent_id=p)
    ops.trash_nodes(store, [x])
    res = S.apply_sync_ops(store, "c1", [_op("i2", "node.indent", {
        "ids": [d], "parent_ids": [x],
    }, "2040-01-01T00:00:00Z")])
    assert res["results"][0]["status"] == "lww_skipped"
    assert store.get("node", d)["parent_id"] == p

    # Older clients without parent_ids keep the previous-sibling behaviour.
    res = S.apply_sync_ops(store, "c1", [_op("i3", "node.indent", {"ids": [d]}, "2040-01-01T00:00:01Z")])
    assert res["results"][0]["status"] == "applied"
    assert store.get("node", d)["parent_id"] == a

    # A replica queues the parents it chose.
    rep = Store.open(tmp_path / "rep.db")
    rep.set_remote("https://example.test")
    ra = ops.create_node(rep, "A")
    rb = ops.create_node(rep, "B")
    ops.indent_nodes(rep, [rb])
    row = rep.read("SELECT op_type, payload_json FROM sync_outbox ORDER BY seq")[-1]
    assert row["op_type"] == "node.indent"
    assert json.loads(row["payload_json"]) == {"ids": [rb], "parent_ids": [ra]}
    rep.close()


def test_stale_branch_switch_rename_and_delete_are_skipped(store):
    """S26: branch ops had no LWW keys, so an offline branch.switch reverted a
    newer switch, and an offline rename or delete beat a newer rename."""
    n = ops.create_node(store, "N")
    alt = V.create_branch(store, n, "alt", switch=False)
    main = store.read_one("SELECT id FROM node_branch WHERE node_id = ? AND name = ?",
                          (n, V.MAIN_BRANCH))["id"]
    S.apply_sync_ops(store, "c2", [_op("s3", "branch.switch", {"node_id": n, "branch_id": alt}, _S25[3])])
    res = S.apply_sync_ops(store, "c1", [_op("s2", "branch.switch", {"node_id": n, "branch_id": main}, _S25[2])])
    assert res["results"][0]["status"] == "lww_skipped"
    assert store.get("node_branch", alt)["is_active"] == 1
    # Every branch row change is stamped, and delta pulls carry the stamp.
    assert store.scalar("SELECT ts FROM sync_lww WHERE entity_key = ?", (f"br:{main}",)) == S.normalize_ts(_S25[3])
    seq = store.sync_seq()
    S.apply_sync_ops(store, "c2", [_op("r3", "branch.rename", {"branch_id": alt, "name": "alt2"}, _S25[3])])
    assert S.get_changes_since(store, seq)["lww"][f"br:{alt}"][0] == S.normalize_ts(_S25[3])

    S.apply_sync_ops(store, "c2", [_op("r5", "branch.rename", {"branch_id": alt, "name": "draft"}, _S25[5])])
    res = S.apply_sync_ops(store, "c1", [
        _op("r4", "branch.rename", {"branch_id": alt, "name": "older"}, _S25[4]),
        _op("p4", "branch.promote", {"branch_id": alt}, _S25[4]),
        _op("s4", "branch.switch", {"node_id": n, "branch_id": main}, _S25[4]),
    ])
    assert [r["status"] for r in res["results"]] == ["lww_skipped"] * 3
    assert store.get("node_branch", alt)["name"] == "draft"

    # A newer switch still applies, after which the stale delete of alt loses.
    res = S.apply_sync_ops(store, "c1", [_op("s6", "branch.switch", {"node_id": n, "branch_id": main}, _S25[6])])
    assert res["results"][0]["status"] == "applied"
    res = S.apply_sync_ops(store, "c1", [_op("d5", "branch.delete", {"branch_id": alt}, _S25[5])])
    assert res["results"][0]["status"] == "lww_skipped"
    assert store.get("node_branch", alt) is not None


# =============================================================================
# S27 (v0.1.54)
# =============================================================================

_S27 = [f"2035-01-01T00:00:0{i}Z" for i in range(8)]


def _child_names(store, parent):
    return [store.get("node", i)["name"] for i in store.index.children(parent)]


def test_create_move_and_outdent_replay_at_the_clients_anchor(store, tmp_path):
    """S27: node.create and node.move replayed a bare sibling index, and
    node.outdent "after the current parent". After another writer added,
    removed or moved a sibling, an offline op put the node somewhere else.
    Clients now send the next sibling (before_id / before_ids) and the parent."""
    p = ops.create_node(store, "P")
    a = ops.create_node(store, "A", parent_id=p)
    b = ops.create_node(store, "B", parent_id=p)
    c = ops.create_node(store, "C", parent_id=p)
    S.apply_sync_ops(store, "c2", [_op("t", "node.trash", {"ids": [a]}, _S27[3])])
    res = S.apply_sync_ops(store, "c1", [_op("n", "node.create", {
        "temp_id": -1, "name": "N", "parent_id": p, "position": 2, "before_id": c,
    }, _S27[2])])
    assert res["results"][0]["status"] == "applied"
    assert _child_names(store, p) == ["B", "N", "C"]
    # Anchor gone: the client's index is the fallback; None anchor = end.
    S.apply_sync_ops(store, "c1", [
        _op("n2", "node.create", {"temp_id": -2, "name": "N2", "parent_id": p, "position": 0, "before_id": a}, _S27[4]),
        _op("n3", "node.create", {"temp_id": -3, "name": "N3", "parent_id": p, "position": 0, "before_id": None}, _S27[4]),
    ])
    assert _child_names(store, p) == ["N2", "B", "N", "C", "N3"]

    q = ops.create_node(store, "Q")
    S.apply_sync_ops(store, "c2", [_op("x", "node.create", {"temp_id": -9, "name": "X", "parent_id": p, "position": 0}, _S27[5])])
    res = S.apply_sync_ops(store, "c1", [_op("m", "node.move", {
        "ids": [q], "parent_id": p, "position": 2, "before_id": c,
    }, _S27[6])])
    assert res["results"][0]["status"] == "applied"
    assert _child_names(store, p) == ["X", "N2", "B", "N", "Q", "C", "N3"]

    # Outdent: another writer (T1, unseen) had moved D from E to F.
    r = ops.create_node(store, "R")
    e = ops.create_node(store, "E", parent_id=r)
    d = ops.create_node(store, "D", parent_id=e)
    f = ops.create_node(store, "F", parent_id=r)
    S.apply_sync_ops(store, "c2", [_op("md", "node.move", {"ids": [d], "parent_id": f}, _S27[1])])
    res = S.apply_sync_ops(store, "c1", [_op("o", "node.outdent", {
        "ids": [d], "parent_ids": [r], "before_ids": [f],
    }, _S27[2])])
    assert res["results"][0]["status"] == "applied"
    assert _child_names(store, r) == ["E", "D", "F"]
    # Older clients keep "after the current parent".
    g = ops.create_node(store, "G", parent_id=f)
    S.apply_sync_ops(store, "c1", [_op("o2", "node.outdent", {"ids": [g]}, _S27[3])])
    assert _child_names(store, r) == ["E", "D", "F", "G"]

    # A replica queues the anchors it used.
    rep = Store.open(tmp_path / "rep.db")
    rep.set_remote("https://example.test")
    ra = ops.create_node(rep, "A")
    rc = ops.create_node(rep, "C")
    rb = ops.create_node(rep, "B", position=1)
    rd = ops.create_node(rep, "D", parent_id=rb)
    ops.move_nodes(rep, [rc], None, 0)
    ops.outdent_nodes(rep, [rd])
    rows = [(r["op_type"], json.loads(r["payload_json"]))
            for r in rep.read("SELECT op_type, payload_json FROM sync_outbox ORDER BY seq")]
    assert rows[2] == ("node.create", {"name": "B", "parent_id": None, "position": 1, "type_id": None,
                                       "notes": "", "temp_id": rb, "before_id": rc})
    assert rows[4][0] == "node.move" and rows[4][1]["before_id"] == ra
    assert rows[5] == ("node.outdent", {"ids": [rd], "parent_ids": [None], "before_ids": [None]})
    rep.close()


# =============================================================================
# S28–S29 (v0.1.55)
# =============================================================================

_S28 = [f"2036-01-01T00:00:0{i}Z" for i in range(8)]


def test_stale_restores_and_field_delete_keep_newer_edits(store):
    """S28: snapshot restores and field deletes replace many rows at once
    with no per-row LWW check, so a stale offline op wiped newer edits."""
    n = ops.create_node(store, "N")
    k = ops.create_node(store, "K", parent_id=n)
    sid = V.create_node_snapshot(store, n, "s")
    S.apply_sync_ops(store, "c2", [_op("r", "node.rename", {"node_id": k, "name": "K-new"}, _S28[3])])
    for i, mode in enumerate(("inplace", "branch")):
        res = S.apply_sync_ops(store, "c1", [_op(f"x{i}", "node_snapshot.restore", {
            "snapshot_id": sid, "mode": mode, "branch_name": "old",
        }, _S28[2])])
        assert res["results"][0]["status"] == "lww_skipped"
    assert _child_names(store, n) == ["K-new"]
    # A copy only adds rows; a newer restore applies.
    res = S.apply_sync_ops(store, "c1", [
        _op("xc", "node_snapshot.restore", {"snapshot_id": sid, "mode": "copy", "temp_id": -1}, _S28[2]),
        _op("x4", "node_snapshot.restore", {"snapshot_id": sid, "mode": "inplace"}, _S28[4]),
    ])
    assert [r["status"] for r in res["results"]] == ["applied", "applied"]
    assert _child_names(store, n) == ["K"]

    dsid = V.create_db_snapshot(store, "db")
    S.apply_sync_ops(store, "c2", [_op("r6", "node.rename", {"node_id": n, "name": "N-new"}, _S28[6])])
    res = S.apply_sync_ops(store, "c1", [_op("d5", "db_snapshot.restore", {"snapshot_id": dsid}, _S28[5])])
    assert res["results"][0]["status"] == "lww_skipped"
    assert store.get("node", n)["name"] == "N-new"
    res = S.apply_sync_ops(store, "c1", [_op("d7", "db_snapshot.restore", {"snapshot_id": dsid}, _S28[7])])
    assert res["results"][0]["status"] == "applied"
    assert store.get("node", n)["name"] == "N"

    tid = ops.create_type(store, "Task")
    t = ops.create_node(store, "T", type_id=tid)
    did = ops.add_field_def(store, "type", tid, "Score", Kind.INTEGER)
    S.apply_sync_ops(store, "c2", [_op("v", "field_value.set", {"node_id": t, "def_id": did, "value": "5"}, "2040-01-01T00:00:03Z")])
    res = S.apply_sync_ops(store, "c1", [_op("fd", "field_def.delete", {"def_id": did}, "2040-01-01T00:00:02Z")])
    assert res["results"][0]["status"] == "lww_skipped"
    assert store.get("field_value", {"node_id": t, "field_def_id": did}) is not None
    res = S.apply_sync_ops(store, "c1", [_op("fd4", "field_def.delete", {"def_id": did}, "2040-01-01T00:00:04Z")])
    assert res["results"][0]["status"] == "applied"


def test_clone_and_restore_to_replay_at_the_clients_anchor(store, tmp_path):
    """S29: S27 for node.clone and node.restore_to (TUI paste from trash)."""
    p = ops.create_node(store, "P")
    a = ops.create_node(store, "A", parent_id=p)
    b = ops.create_node(store, "B", parent_id=p)
    c = ops.create_node(store, "C", parent_id=p)
    z = ops.create_node(store, "Z")
    ops.trash_nodes(store, [z])
    S.apply_sync_ops(store, "c2", [_op("t", "node.trash", {"ids": [a]}, _S28[3])])
    res = S.apply_sync_ops(store, "c1", [
        _op("cl", "node.clone", {"ids": [b], "parent_id": p, "position": 2, "before_id": c, "temp_ids": [-1]}, _S28[4]),
        _op("rt", "node.restore_to", {"ids": [z], "parent_id": p, "position": 3, "before_id": c}, _S28[4]),
    ])
    assert [r["status"] for r in res["results"]] == ["applied", "applied"]
    assert _child_names(store, p) == ["B", "B", "Z", "C"]

    rep = Store.open(tmp_path / "rep.db")
    rep.set_remote("https://example.test")
    ra = ops.create_node(rep, "A")
    rb = ops.create_node(rep, "B")
    out = ops.clone_nodes(rep, [ra], None, 1)
    rz = ops.create_node(rep, "Z")
    ops.trash_nodes(rep, [rz])
    ops.restore_nodes_to(rep, [rz], None, 0)
    rows = [(r["op_type"], json.loads(r["payload_json"]))
            for r in rep.read("SELECT op_type, payload_json FROM sync_outbox ORDER BY seq")]
    clone = next(pl for t, pl in rows if t == "node.clone")
    assert clone["temp_ids"] == out and clone["before_id"] == rb
    restore = next(pl for t, pl in rows if t == "node.restore_to")
    assert restore["before_id"] == ra
    rep.close()


# =============================================================================
# S30 (v0.1.56)
# =============================================================================

_S30 = [f"2037-01-01T00:00:0{i}Z" for i in range(8)]


def test_stale_type_delete_and_trash_keep_newer_members(store):
    """S30: type.delete and node.trash also change rows hanging off their
    target (nodes of the type, its fields; the trashed subtree). A stale
    offline delete took rows another writer had added after it."""
    tid = ops.create_type(store, "Task")
    x = ops.create_node(store, "X")
    S.apply_sync_ops(store, "c2", [_op("ct", "node.change_type", {"ids": [x], "type_id": tid}, _S30[3])])
    res = S.apply_sync_ops(store, "c1", [_op("d", "type.delete", {"type_id": tid}, _S30[2])])
    assert res["results"][0]["status"] == "lww_skipped"
    assert store.get("node", x)["type_id"] == tid

    t2 = ops.create_type(store, "Note")
    S.apply_sync_ops(store, "c2", [_op("fa", "field_def.add", {
        "owner_kind": "type", "owner_id": t2, "name": "Due", "kind": "date", "temp_id": -1,
    }, _S30[3])])
    res = S.apply_sync_ops(store, "c1", [_op("d2", "type.delete", {"type_id": t2}, _S30[2])])
    assert res["results"][0]["status"] == "lww_skipped"
    res = S.apply_sync_ops(store, "c1", [_op("d4", "type.delete", {"type_id": t2}, _S30[4])])
    assert res["results"][0]["status"] == "applied"
    assert store.get("type", t2) is None

    # Folder trashed offline at T2; another writer added a note inside at T3.
    folder = ops.create_node(store, "Folder")
    other = ops.create_node(store, "Other")
    res = S.apply_sync_ops(store, "c2", [_op("n", "node.create", {
        "temp_id": -5, "name": "New note", "parent_id": folder,
    }, _S30[3])])
    note = res["id_map"]["node"]["-5"]
    res = S.apply_sync_ops(store, "c1", [_op("t", "node.trash", {"ids": [folder, other]}, _S30[2])])
    assert res["results"][0]["status"] == "applied"
    assert store.index.is_live(folder) and store.index.is_live(note)
    assert not store.index.is_live(other)
    res = S.apply_sync_ops(store, "c1", [_op("t4", "node.trash", {"ids": [folder]}, _S30[4])])
    assert res["results"][0]["status"] == "applied"
    assert not store.index.is_live(folder)

    # field_def.bulk_delete: the value set after the delete keeps its field.
    m1 = ops.create_node(store, "M1")
    m2 = ops.create_node(store, "M2")
    ops.add_adhoc_field_to_many(store, [m1, m2], "Qty", Kind.INTEGER)
    d1, d2 = (next(d.id for d in ops.node_fields(store, m) if d.name == "Qty") for m in (m1, m2))
    S.apply_sync_ops(store, "c2", [_op("q", "field_value.set", {"node_id": m1, "def_id": d1, "value": "7"}, _S30[3])])
    res = S.apply_sync_ops(store, "c1", [_op("bd", "field_def.bulk_delete", {
        "ids": [m1, m2], "name": "Qty", "def_ids": [d1, d2],
    }, _S30[2])])
    assert res["results"][0]["status"] == "applied"
    assert store.get("field_def", d1) is not None and store.get("field_def", d2) is None


# =============================================================================
# S31 (v0.1.57)
# =============================================================================

_S31 = [f"2038-01-01T00:00:0{i}Z" for i in range(8)]


def test_stale_profile_and_type_field_delete_keep_newer_dependents(store):
    """S31: planner_profile.delete drops the profile's contexts and planner
    state, and deleting a type field drops subtypes' overrides of it. A stale
    offline delete removed ones another writer had added after it."""
    pid = ops.create_planner_profile(store, "Work")
    res = S.apply_sync_ops(store, "c2", [_op("c", "planner_context.save", {
        "profile_id": pid, "name": "Calls", "tags": ["call"], "temp_id": -1,
    }, _S31[3])])
    cid = res["id_map"]["planner_context"]["-1"]
    res = S.apply_sync_ops(store, "c1", [_op("d", "planner_profile.delete", {"profile_id": pid}, _S31[2])])
    assert res["results"][0]["status"] == "lww_skipped"
    assert store.get("planner_context", cid) is not None

    home = ops.create_planner_profile(store, "Home")
    S.apply_sync_ops(store, "c2", [_op("cfg", "planner_state.set_config", {"profile_id": home, "config": {"x": 1}}, _S31[3])])
    res = S.apply_sync_ops(store, "c1", [_op("d2", "planner_profile.delete", {"profile_id": home}, _S31[2])])
    assert res["results"][0]["status"] == "lww_skipped"
    res = S.apply_sync_ops(store, "c1", [_op("d4", "planner_profile.delete", {"profile_id": home}, _S31[4])])
    assert res["results"][0]["status"] == "applied"
    assert store.get("planner_profile", home) is None

    tid = ops.create_type(store, "Task")
    sub = ops.create_type(store, "Bug", parent_id=tid)
    did = ops.add_field_def(store, "type", tid, "Score", Kind.INTEGER)
    S.apply_sync_ops(store, "c2", [_op("o", "field_def.override", {
        "type_id": sub, "base_def_id": did, "default_value": "3",
    }, _S31[3])])
    res = S.apply_sync_ops(store, "c1", [_op("fd", "field_def.delete", {"def_id": did}, _S31[2])])
    assert res["results"][0]["status"] == "lww_skipped"
    assert store.get("field_def", did) is not None


# =============================================================================
# S32 (v0.1.58)
# =============================================================================

def test_far_future_op_timestamp_cannot_block_later_edits(store, monkeypatch):
    """S32: a device with its clock set ahead stamped LWW with its own
    (future) time, so every other writer's edit to those fields was skipped
    until real time caught up. Rows already fell back to the server clock."""
    from datetime import UTC, datetime, timedelta

    monkeypatch.setattr(S, "LWW_CLOCK_AHEAD", S.MAX_CLIENT_CLOCK_AHEAD)
    n = ops.create_node(store, "N")
    res = S.apply_sync_ops(store, "skewed", [_op("a", "node.rename", {"node_id": n, "name": "Skewed"},
                                                  "2099-01-01T00:00:00Z")])
    assert res["results"][0]["status"] == "applied"
    stamp = store.scalar("SELECT ts FROM sync_lww WHERE entity_key = ?", (f"node:{n}:name",))
    assert stamp < "2099"
    assert store.get("node", n)["modified_at"] == stamp
    now = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    res = S.apply_sync_ops(store, "honest", [_op("b", "node.rename", {"node_id": n, "name": "Now"}, now)])
    assert res["results"][0]["status"] == "applied"
    assert store.get("node", n)["name"] == "Now"
    # A timestamp within the allowed skew is kept as sent.
    near = (datetime.now(UTC) + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    res = S.apply_sync_ops(store, "c3", [_op("c", "node.rename", {"node_id": n, "name": "Near"}, near)])
    assert res["results"][0]["status"] == "applied"
    assert store.scalar("SELECT ts FROM sync_lww WHERE entity_key = ?", (f"node:{n}:name",)) == S.normalize_ts(near)


def test_merged_type_keeps_style_order_and_child_type(store):
    tid = ops.create_type(store, "Task", color="red")
    other = ops.create_type(store, "Note")
    response = S.apply_sync_ops(store, "browser", [
        _op("new", "type.create", {"temp_id": -1, "name": "Task"}, _S22[1]),
        _op("style", "type.style", {"type_id": -1, "color": "blue", "add_tags": ["mine"]}, _S22[2]),
        _op("child", "type.child_type", {"type_id": -1, "child_type_id": other}, _S22[3]),
        _op("shift", "type.shift", {"type_id": -1, "direction": "down"}, _S22[4]),
    ])
    assert [r["status"] for r in response["results"]] == ["applied"] + ["lww_skipped"] * 3
    row = store.get("type", tid)
    assert row["color"] == "red" and row["position"] == 0 and row["child_type_id"] is None
    assert not T.own_default_tags(store, tid)


@pytest.mark.parametrize("bad", [
    {"ts": 123},
    {"ts": "0001-01-01T00:00:00+01:00"},
    {"type": "type.rename", "payload": {"type_id": 2**70, "name": "bad"}},
    {"type": "node.create", "payload": {"name": "Bad mapping", "temp_id": -1.5}},
])
def test_malformed_timestamp_or_id_does_not_block_batch(store, bad):
    n = ops.create_node(store, "Before")
    batch = [
        _op("bad", "node.rename", {"node_id": n, "name": "bad"}, _S22[1]) | bad,
        _op("ok", "node.rename", {"node_id": n, "name": "After"}, _S22[2]),
    ]
    client = TestClient(create_app(store))
    for retry in (False, True):
        reply = client.post("/api/sync/push", headers=API_HDR, json={"client_id": "phone", "ops": batch})
        assert reply.status_code == 200
        results = reply.json()["results"]
        assert [r["status"] for r in results] == ["error", "applied"]
        assert not reply.json()["id_map"]
        assert all(r.get("duplicate", False) == retry for r in results)
    assert store.get("node", n)["name"] == "After"
    assert not store.scalar("SELECT id FROM node WHERE name = 'Bad mapping'")


def test_delta_includes_mount_currency(store):
    seq = store.sync_seq()
    assert S.get_changes_since(store, seq, default_currency="EUR")["default_currency"] == "EUR"
    ops.create_node(store, "Change")
    assert S.get_changes_since(store, seq, default_currency="USD")["default_currency"] == "USD"


def test_stale_kind_change_cannot_discard_newer_time(store):
    n = ops.create_node(store, "Appointment")
    did = ops.add_field_def(store, "node", n, "When", "datetime")
    newer = "2026-03-07T15:30:00Z"
    S.apply_sync_ops(store, "other", [
        _op("edit", "field_value.set", {"node_id": n, "def_id": did, "value": newer}, _S22[3]),
    ])
    change = {"def_id": did, "kind": "date"}
    reply = S.apply_sync_ops(store, "phone", [_op("convert", "field_def.update", change, _S22[2])])
    assert reply["results"][0]["status"] == "lww_skipped"
    assert store.get("field_def", did)["kind"] == "datetime"
    assert store.scalar("SELECT value_text FROM field_value WHERE field_def_id = ?", (did,)) == newer
    reply = S.apply_sync_ops(store, "phone", [_op("later", "field_def.update", change, _S22[4])])
    assert reply["results"][0]["status"] == "applied"
    assert store.get("field_def", did)["kind"] == "date"


@pytest.mark.parametrize("key", ["Straße", "STRASSE"])
def test_mixed_field_sort_matches_browser(store, key):
    p = ops.create_node(store, "Parent")
    ops.create_node(store, "Missing", p)
    for name, kind, value in [("Text", "string", "alpha"), ("Ten", "integer", "10"), ("Two", "integer", "2")]:
        child = ops.create_node(store, name, p)
        did = ops.add_field_def(store, "node", child, "Straße", kind)
        ops.set_field_value(store, child, did, value)
    for descending, expected in [(False, ["Two", "Ten", "Text"]), (True, ["Text", "Ten", "Two"])]:
        r = S.apply_sync_ops(store, "phone", [_op(str(descending), "node.sort", {
            "parent_id": p, "key": key, "descending": descending,
        }, _S22[1])])
        assert r["results"][0]["status"] == "applied"
        assert _child_names(store, p) == [*expected, "Missing"]


def test_retried_browser_undo_returns_receipt_once(store):
    with TestClient(create_app(store), headers=API_HDR) as client:
        def push(*edits):
            response = client.post("/api/sync/push", json={"client_id": "phone", "ops": edits})
            assert response.status_code == 200
            return response.json()["results"]

        push(_op("first", "node.create", {"name": "First", "temp_id": -1}, _S22[1]),
             _op("second", "node.create", {"name": "Second", "temp_id": -2}, _S22[2]))
        undo = _op("undo", "undo", {}, _S22[3])
        receipt, = push(undo)
        retry, = push(undo)
        assert receipt["status"] == "applied" and receipt["label"]
        assert retry == {**receipt, "duplicate": True}
        assert _child_names(store, None) == ["First"]


def _statuses(reply):
    return [r["status"] for r in reply["results"]]


def test_later_queued_edit_wins_after_clock_was_set_back(store):
    n = ops.create_node(store, "Before")
    reply = S.apply_sync_ops(store, "phone", [
        _op("fast", "node.rename", {"node_id": n, "name": "First"}, _S22[3]),
        _op("fixed", "node.rename", {"node_id": n, "name": "Second"}, _S22[1]),
    ])
    assert _statuses(reply) == ["applied", "applied"]
    assert store.get("node", n)["name"] == "Second"


def test_making_room_for_a_sibling_does_not_block_older_moves(store):
    folder = ops.create_node(store, "Folder")
    inside = ops.create_node(store, "Inside", folder)
    a, b, c = [ops.create_node(store, name) for name in "ABC"]
    S.apply_sync_ops(store, "other", [
        _op("new", "node.create", {"name": "New", "position": 0, "before_id": folder}, _S22[3]),
    ])
    reply = S.apply_sync_ops(store, "phone", [
        _op("move", "node.move", {"ids": [a], "parent_id": folder, "position": 0, "before_id": inside}, _S22[1]),
        _op("shift", "node.shift", {"ids": [c], "delta": -1, "parent_ids": [None], "before_ids": [b]}, _S22[2]),
    ])
    assert _statuses(reply) == ["applied", "applied"]
    assert store.index.children(folder) == [a, inside]
    assert _child_names(store, None) == ["New", "Folder", "C", "B"]
    # Nodes somebody did place later keep that place, also after a sort.
    S.apply_sync_ops(store, "other", [_op("sort", "node.sort", {"parent_id": None, "key": "name"}, _S22[4])])
    reply = S.apply_sync_ops(store, "phone", [
        _op("late", "node.shift", {"ids": [c], "delta": 1, "parent_ids": [None], "before_ids": [None]}, _S22[3]),
    ])
    assert _statuses(reply) == ["lww_skipped"]
    assert _child_names(store, None) == ["B", "C", "Folder", "New"]


_NAMED = [
    ("saved_search", "search_id", {"query": "tea"}),
    ("voice_readout", "readout_id", {"query": "tea"}),
    ("planner_context", "context_id", {"profile_id": 1, "tags": ["shop"]}),
]


@pytest.mark.parametrize("kind,key,extra", _NAMED)
def test_merged_named_save_cannot_rename_or_delete_other_writers_row(store, kind, key, extra):
    reply = S.apply_sync_ops(store, "other", [_op("o", f"{kind}.save", {"name": "Mine", "temp_id": -1, **extra}, _S22[0])])
    row = reply["results"][0]["id"]
    reply = S.apply_sync_ops(store, "phone", [
        _op("save", f"{kind}.save", {"name": "Mine", "temp_id": -9, **extra}, _S22[1]),
        _op("rename", f"{kind}.update", {key: -9, "name": "Renamed", **extra}, _S22[2]),
        _op("delete", f"{kind}.delete", {key: -9}, _S22[3]),
        _op("undo", "tx.replay", {"reverse": True, "ops": [
            {"t": kind, "op": "i", "row": {**store.get(kind, row), "id": -9}}]}, _S22[4]),
    ])
    assert reply["results"][0]["merged"] is True
    assert _statuses(reply) == ["applied", "lww_skipped", "lww_skipped", "lww_skipped"]
    assert store.get(kind, row)["name"] == "Mine"
    # The creator, and anyone who has seen the real row, can still delete it.
    reply = S.apply_sync_ops(store, "other", [_op("o2", f"{kind}.delete", {key: -1}, _S22[4])])
    assert _statuses(reply) == ["applied"]


@pytest.mark.parametrize("kind,key,extra", _NAMED)
def test_list_reorder_keeps_its_neighbour_and_does_not_block_edits(store, kind, key, extra):
    def save(name):
        return S.apply_sync_ops(store, "setup", [
            _op(f"save-{name}", f"{kind}.save", {"name": name, **extra}, "2032-01-01T00:00:00Z")])["results"][0]["id"]

    _, b, c, x = [save(name) for name in "ABCX"]
    # Another device moves X to between B and C, after the phone's edits.
    S.apply_sync_ops(store, "other", [_op("x", f"{kind}.shift", {key: x, "delta": -1, "next_id": c}, _S22[1])])
    reply = S.apply_sync_ops(store, "phone", [
        _op("rename", f"{kind}.update", {key: c, "name": "C2", "rename_only": True, **extra}, _S22[0]),
        _op("shift", f"{kind}.shift", {key: c, "delta": -1, "next_id": b}, _S22[2]),
    ])
    assert _statuses(reply) == ["applied", "applied"]
    names = [r["name"] for r in store.read(f"SELECT name FROM {kind} ORDER BY position")]
    assert names == ["A", "C2", "B", "X"]
    keys = S.get_changes_since(store, 0)["lww"]
    assert any(k.endswith(f":{c}:position") for k in keys)


def test_type_reorder_keeps_its_neighbour(store):
    a, b = [ops.create_type(store, name) for name in "AB"]
    x = ops.create_type(store, "X", position=1)
    root = store.get("type", a)["parent_id"]
    reply = S.apply_sync_ops(store, "phone", [
        _op("shift", "type.shift", {"type_id": b, "direction": "up", "parent_id": root, "next_id": a}, "2035-01-01T00:00:00Z"),
        _op("create", "type.create", {"name": "Y", "parent_id": root, "position": 1, "next_id": x}, "2035-01-01T00:00:01Z"),
        _op("move", "type.move", {"type_id": a, "parent_id": root, "position": 0, "next_id": None}, "2035-01-01T00:00:02Z"),
    ])
    assert _statuses(reply) == ["applied"] * 3
    assert [t.name for t in T.child_types(store, root)] == ["B", "Y", "X", "A"]


def test_paste_below_a_vanished_sibling_stays_under_its_parent(store):
    p = ops.create_node(store, "P")
    b = ops.create_node(store, "B", p)
    ops.create_node(store, "C", p)
    ops.trash_nodes(store, [b])
    reply = S.apply_sync_ops(store, "phone", [
        _op("paste", "node.paste_outline",
            {"parent_id": p, "where": "below", "target_id": b, "text": "Pasted"}, _S22[1]),
    ])
    assert _statuses(reply) == ["applied"]
    assert _child_names(store, p) == ["C", "Pasted"]
    assert _child_names(store, None) == ["P"]


@pytest.mark.parametrize("reverse", [False, True])
def test_replayed_trash_keeps_nodes_added_since(store, reverse):
    folder = ops.create_node(store, "Folder")
    row = store.get("node", folder)
    trashed = {"deleted_at": _S22[1], "deleted_batch": 1, "orig_position": 0, "position": -1}
    live = {k: row[k] for k in trashed}
    old, new = (trashed, live) if reverse else (live, trashed)
    S.apply_sync_ops(store, "other", [
        _op("child", "node.create", {"name": "New", "parent_id": folder}, _S22[3])])
    replay = {"reverse": reverse, "ops": [{"t": "node", "op": "u", "pk": {"id": folder}, "old": old, "new": new}]}
    assert _statuses(S.apply_sync_ops(store, "tui", [_op("stale", "tx.replay", replay, _S22[2])])) == ["lww_skipped"]
    assert store.index.is_live(folder)
    assert _statuses(S.apply_sync_ops(store, "tui", [_op("newer", "tx.replay", replay, _S22[4])])) == ["applied"]
    assert not store.index.is_live(folder)


def test_stale_type_delete_keeps_newer_child_type_choice(store):
    t, x = ops.create_type(store, "T"), ops.create_type(store, "X")
    S.apply_sync_ops(store, "other", [_op("use", "type.child_type", {"type_id": x, "child_type_id": t}, _S22[3])])
    assert _statuses(S.apply_sync_ops(store, "phone", [_op("d", "type.delete", {"type_id": t}, _S22[2])])) == ["lww_skipped"]
    assert store.get("type", x)["child_type_id"] == t
    assert _statuses(S.apply_sync_ops(store, "phone", [_op("d2", "type.delete", {"type_id": t}, _S22[4])])) == ["applied"]


def test_stale_replay_keeps_newer_branch_edit(store):
    n = ops.create_node(store, "N")
    bid = V.create_branch(store, n, "draft", switch=False)
    S.apply_sync_ops(store, "other", [_op("same", "branch.rename", {"branch_id": bid, "name": "draft"}, _S22[3])])
    replay = {"ops": [{"t": "node_branch", "op": "u", "pk": {"id": bid}, "old": {"name": "draft"}, "new": {"name": "old"}}]}
    assert _statuses(S.apply_sync_ops(store, "tui", [_op("r", "tx.replay", replay, _S22[2])])) == ["lww_skipped"]
    assert store.get("node_branch", bid)["name"] == "draft"


def test_unstorable_value_or_deep_query_fails_only_its_op(store):
    n = ops.create_node(store, "N")
    row = {k: v for k, v in store.get("node", n).items()} | {"id": 999, "from_a_newer_schema": 1}
    bad = [
        ("type.create", {"name": "T", "icon": {"a": 1}}),
        ("bookmark.add", {"node_id": n, "name": ["a"]}),
        ("saved_search.save", {"name": "deep", "query": "(" * 3000 + "x" + ")" * 3000}),
        ("tx.replay", {"ops": [{"t": "node", "op": "i", "row": row}]}),
    ]
    edits = [_op(str(i), t, p, _S22[1]) for i, (t, p) in enumerate(bad)]
    edits.append(_op("good", "node.rename", {"node_id": n, "name": "Renamed"}, _S22[1]))
    with TestClient(create_app(store), headers=API_HDR) as client:
        reply = client.post("/api/sync/push", json={"client_id": "phone", "ops": edits})
    assert reply.status_code == 200
    assert _statuses(reply.json()) == ["error"] * len(bad) + ["applied"]


def test_busy_database_is_not_recorded_as_an_op_error(store, monkeypatch):
    n = ops.create_node(store, "N")
    edit = _op("retry", "node.rename", {"node_id": n, "name": "Renamed"}, _S22[1])

    def full(*args, **kwargs):
        error = sqlite3.OperationalError("database or disk is full")
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
        raise error

    with monkeypatch.context() as m:
        m.setattr(ops, "rename_node", full)
        with pytest.raises(sqlite3.OperationalError):
            S.apply_sync_ops(store, "phone", [edit])
    assert _statuses(S.apply_sync_ops(store, "phone", [edit])) == ["applied"]
    assert store.get("node", n)["name"] == "Renamed"


def test_move_places_every_selected_node_even_one_already_there(store):
    folder = ops.create_node(store, "Folder")
    a, b, c = [ops.create_node(store, name, folder) for name in "ABC"]
    x = ops.create_node(store, "X")
    reply = S.apply_sync_ops(store, "other", [
        _op("move", "node.move", {"ids": [c, x], "parent_id": folder, "position": 0, "before_id": a}, _S22[3]),
    ])
    assert _statuses(reply) == ["applied"]
    order = store.index.children(folder)
    assert sorted(order[:2]) == sorted([c, x]) and order[2:] == [a, b]
    reply = S.apply_sync_ops(store, "phone", [
        _op("old", "node.shift", {"ids": [c], "delta": 3, "parent_ids": [folder], "before_ids": [None]}, _S22[2]),
        _op("room", "node.shift", {"ids": [a], "delta": 1, "parent_ids": [folder], "before_ids": [None]}, _S22[2]),
    ])
    assert _statuses(reply) == ["lww_skipped", "applied"]
    assert store.index.children(folder) == [*order[:2], b, a]
