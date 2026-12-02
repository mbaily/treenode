"""Tests for the append-only cross-session event log (core, migration, API, and TUI)."""

import sqlite3

from starlette.testclient import TestClient

from treenode.core import ops, versioning as V
from treenode.core.store import Store
from treenode.db.schema import SCHEMA_VERSION
from treenode.web.app import create_app
from uihelp import run_ui


def test_event_log_records_across_sessions_and_filters():
    s = Store.memory()
    a = ops.create_node(s, "Alpha")
    b = ops.create_node(s, "Beta")
    with s.as_session("web:sess1234"):
        ops.rename_node(s, a, "Alpha Prime")
        ops.add_manual_tags(s, [b], ["important"])

    all_events = s.event_log()
    assert len(all_events) == 4
    # Newest first
    assert all_events[0]["label"] == "Tag #important"
    assert all_events[0]["source"] == "web:sess1234"
    assert all_events[0]["nodes"] == [{"id": b, "name": "Beta"}]
    assert all_events[1]["label"] == "Rename to 'Alpha Prime'"
    assert all_events[1]["nodes"] == [{"id": a, "name": "Alpha Prime"}]

    # Source filtering
    tui_events = s.event_log(source="tui")
    web_events = s.event_log(source="web")
    assert len(tui_events) == 2
    assert len(web_events) == 2
    assert all(e["source"] == "tui" for e in tui_events)
    assert all(e["source"].startswith("web:") for e in web_events)

    # Node filtering: Alpha should only see Create Alpha + Rename Alpha Prime (NOT Beta!)
    a_events = s.event_log(node_id=a)
    assert [e["label"] for e in a_events] == ["Rename to 'Alpha Prime'", "Create 'Alpha'"]
    b_events = s.event_log(node_id=b)
    assert [e["label"] for e in b_events] == ["Tag #important", "Create 'Beta'"]

    # Text query filtering
    assert len(s.event_log(query="prime")) == 1
    assert len(s.event_log(query="beta")) == 2

    # Cursor pagination
    page1 = s.event_log(limit=2)
    assert len(page1) == 2
    page2 = s.event_log(before_id=page1[-1]["id"], limit=2)
    assert len(page2) == 2
    assert [e["id"] for e in page1] + [e["id"] for e in page2] == [e["id"] for e in all_events]
    s.close()


def test_event_log_ignores_bystander_sibling_shifts():
    s = Store.memory()
    a = ops.create_node(s, "A")
    b = ops.create_node(s, "B")
    c = ops.create_node(s, "C")
    # Deleting B shifts C's position from 2 to 1; C should NOT appear in Delete 'B' event
    ops.trash_nodes(s, [b])
    c_events = s.event_log(node_id=c)
    assert [e["label"] for e in c_events] == ["Create 'C'"]
    b_events = s.event_log(node_id=b)
    assert [e["label"] for e in b_events] == ["Delete 1 node", "Create 'B'"]
    # Moving C above A shifts A's position; A should NOT be logged for Move C
    ops.move_nodes(s, [c], None, 0)
    assert [e["label"] for e in s.event_log(node_id=a)] == ["Create 'A'"]
    assert s.event_log(node_id=c)[0]["label"] == "Move 1 node"
    s.close()


def test_event_log_append_only_survives_undo_clear_and_purge():
    s = Store.memory(undo_depth=2)
    n1 = ops.create_node(s, "Ephemeral")
    ops.rename_node(s, n1, "Renamed")
    ops.set_notes(s, n1, "some notes")
    # undo_depth=2 pruned oldest undo_group, but event_log kept all 3
    assert len(s.undo_history()) == 2
    assert len(s.event_log()) == 3

    # Undo + redo are logged as events
    s.undo()
    s.redo()
    labels = [e["label"] for e in s.event_log()]
    assert labels[0] == "Redo: Edit notes"
    assert labels[1] == "Undo: Edit notes"

    # clear_undo does not touch event_log
    s.clear_undo()
    assert s.undo_history() == []
    assert len(s.event_log()) == 5

    # Trash + hard purge preserves the node name in the purge event
    ops.trash_nodes(s, [n1])
    ops.purge_nodes(s, [n1])
    purge_ev = s.event_log()[0]
    assert purge_ev["label"] == "Purge 1 node"
    assert purge_ev["nodes"] == [{"id": n1, "name": "Renamed"}]

    # Whole-DB snapshot create/delete/restore recorded and event_log preserved
    snap_id = V.create_db_snapshot(s, "checkpoint")
    n2 = ops.create_node(s, "AfterSnap")
    V.restore_db_snapshot(s, snap_id)
    assert not s.index.is_live(n2)
    V.delete_db_snapshot(s, snap_id)
    top_labels = [e["label"] for e in s.event_log()[:5]]
    assert top_labels == [
        "Delete DB snapshot 'checkpoint'",
        "Restore DB snapshot 'checkpoint'",
        "DB snapshot 'Before restore: checkpoint'",
        "Create 'AfterSnap'",
        "DB snapshot 'checkpoint'",
    ]
    s.close()


def test_migrate_v7_to_v8(tmp_path):
    p = tmp_path / "v7.db"
    s = Store.open(p)
    ops.create_node(s, "Existing")
    s.close()

    # Simulate a schema v7 DB without event_log tables
    conn = sqlite3.connect(p)
    conn.execute("DROP TABLE event_log_node")
    conn.execute("DROP TABLE event_log")
    conn.execute("UPDATE meta SET value = '7' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    s2 = Store.open(p)
    assert s2.scalar("SELECT value FROM meta WHERE key = 'schema_version'") == str(SCHEMA_VERSION)
    assert s2.event_log() == []
    ops.create_node(s2, "AfterMigration")
    assert [e["label"] for e in s2.event_log()] == ["Create 'AfterMigration'"]
    s2.close()


def test_web_api_events_endpoint():
    s = Store.memory()
    a = ops.create_node(s, "Work")
    b = ops.create_node(s, "Play")
    with s.as_session("web:abc999"):
        ops.rename_node(s, a, "Deep Work")

    app = create_app(s)
    client = TestClient(app)

    r = client.get("/api/events")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["has_more"] is False
    assert [e["label"] for e in body["events"]] == [
        "Rename to 'Deep Work'",
        "Create 'Play'",
        "Create 'Work'",
    ]

    # Filter by node_id
    r_node = client.get(f"/api/events?node_id={a}")
    assert [e["label"] for e in r_node.json()["events"]] == [
        "Rename to 'Deep Work'",
        "Create 'Work'",
    ]

    # Filter by source=web
    r_web = client.get("/api/events?source=web")
    assert len(r_web.json()["events"]) == 1
    assert r_web.json()["events"][0]["label"] == "Rename to 'Deep Work'"

    # Pagination limit=2 + before_id
    r_p1 = client.get("/api/events?limit=2")
    assert r_p1.json()["has_more"] is True
    last_id = r_p1.json()["events"][-1]["id"]
    r_p2 = client.get(f"/api/events?limit=2&before_id={last_id}")
    assert r_p2.json()["has_more"] is False
    assert len(r_p2.json()["events"]) == 1
    assert r_p2.json()["events"][0]["nodes"] == [{"id": a, "name": "Work"}]
    s.close()


def test_tui_event_log_screen(store):
    a = ops.create_node(store, "Alpha")
    b = ops.create_node(store, "Beta")
    with store.as_session("web:browser1"):
        ops.rename_node(store, b, "Beta Web")

    async def s(ui):
        # Open via g l
        await ui.press("g", "l")
        assert ui.screen_name == "EventLogScreen"
        assert len(ui.screen.items) == 3
        assert ui.screen.items[0]["label"] == "Rename to 'Beta Web'"

        # Cycle source filter: all -> tui -> web -> all
        await ui.press("s")
        assert ui.screen.source_filter == "tui"
        assert len(ui.screen.items) == 2
        await ui.press("s")
        assert ui.screen.source_filter == "web"
        assert len(ui.screen.items) == 1
        await ui.press("s")
        assert ui.screen.source_filter == "all"
        assert len(ui.screen.items) == 3

        # Filter by text
        await ui.press("slash")
        await ui.enter_text("Alpha")
        assert len(ui.screen.items) == 1
        assert ui.screen.items[0]["nodes"] == [{"id": a, "name": "Alpha"}]

        # Press Enter to jump to Alpha in the tree
        await ui.press("enter")
        assert ui.screen_name == "TreeScreen"
        assert ui.cursor_name == "Alpha"

        # Open node-scoped log via :log here
        await ui.cmd("log here")
        assert ui.screen_name == "EventLogScreen"
        assert ui.screen.node_id == a
        assert len(ui.screen.items) == 1
        # Toggle scope with 'a' to show all events
        await ui.press("a")
        assert ui.screen.node_id is None
        assert len(ui.screen.items) == 3
        await ui.press("q")

        # Open node-scoped log from Details screen with 'L'
        await ui.goto("Beta Web")
        await ui.press("e")
        assert ui.screen_name == "DetailsScreen"
        await ui.press("L")
        assert ui.screen_name == "EventLogScreen"
        assert ui.screen.node_id == b
        assert [ev["label"] for ev in ui.screen.items] == ["Rename to 'Beta Web'", "Create 'Beta'"]
        await ui.press("q", "q")

    run_ui(store, s)
