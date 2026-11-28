"""Comprehensive tests for node branches, nested branches, node snapshots,
whole-DB snapshots, structured diffs, undo/redo, TUI screens, and Web E2E."""

from __future__ import annotations

import shutil
import socket
import threading
import time

import pytest
from starlette.testclient import TestClient

from conftest import dump
from treenode.core import ops
from treenode.core import versioning as V
from treenode.core.check import check
from treenode.core.fields import Kind
from treenode.core.rollup import rollups
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from treenode.core.tagops import all_tags
from treenode.errors import NameConflictError, ReadOnlyError, ValidationError
from treenode.web.app import create_app
from uihelp import run_ui

SYNC_HDR = {"X-Requested-With": "treenode"}
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# =============================================================================
# Core: Node Branches, Nested Branches, External Links/Bookmarks, Undo/Redo
# =============================================================================

def test_branch_subtree_switch_preserves_ids_links_bookmarks_and_isolates_queries(store):
    t_task = ops.create_type(store, "Task")
    cost_did = ops.add_field_def(store, "type", t_task, "Cost", Kind.INTEGER, rollup="sum")

    proj = ops.create_node(store, "Project", type_id=t_task)
    c1 = ops.create_node(store, "Task A", proj, type_id=t_task)
    ops.set_field_value(store, c1, cost_did, 100)
    ops.add_manual_tags(store, [c1], ["mainonly"])
    sh_did = ops.add_field_def(store, "node", proj, "Budget", Kind.SPREADSHEET)
    ops.update_sheet(store, proj, sh_did, Sheet.empty().set_cell(0, 0, "100").set_cell(0, 1, "=A1*2"))

    # External node linking to child c1 + bookmark on c1
    ext = ops.create_node(store, "External")
    link_did = ops.add_field_def(store, "node", ext, "Target", Kind.NODE_LINK)
    ops.set_field_value(store, ext, link_did, c1)
    bm_id = ops.set_bookmark(store, c1, letter="a", name="MainTaskA")

    # Create branch 'plan-b' (auto-switches)
    b_alt = V.create_branch(store, proj, "plan-b", switch=True)
    assert V.active_branch_name(store, proj) == "plan-b"
    assert V.active_non_main_branches(store) == {proj: "plan-b"}
    assert check(store) == []

    # c1 from main is now in an inactive branch — NOT live, NOT trashed, link & bookmark intact!
    assert not store.index.is_live(c1)
    assert not store.index.is_trashed(c1)
    assert store.index.is_in_inactive_branch(c1)
    assert V.inactive_branch_label(store, c1) == "main"
    assert ops.node_values(store, ext)[link_did] == c1
    assert store.get("bookmark", bm_id)["node_id"] == c1

    # Edit plan-b: rename root, edit sheet, change child cost, add new child
    ops.rename_node(store, proj, "Project (Stretch)")
    ops.set_notes(store, proj, "Stretch plan notes")
    alt_kids = store.index.children(proj)
    assert len(alt_kids) == 1
    alt_c1 = alt_kids[0]
    assert alt_c1 != c1
    ops.set_field_value(store, alt_c1, cost_did, 500)
    alt_c2 = ops.create_node(store, "Task B", proj, type_id=t_task)
    ops.set_field_value(store, alt_c2, cost_did, 250)
    alt_sh_did = ops.spreadsheet_fields(store, proj)[0].id
    ops.update_sheet(store, proj, alt_sh_did, Sheet.empty().set_cell(0, 0, "500").set_cell(0, 1, "=A1*2"))

    # Rollup & search only see active branch (500 + 250 = 750, NOT 100 from main!)
    ru = {r.field: r.value for r in rollups(store, proj)}
    assert ru["Cost"] == 750
    assert "Task B" in [store.index.get(i).name for i in store.index.walk()]
    assert "mainonly" in all_tags(store)  # alt_c1 cloned the tag
    ops.remove_manual_tags(store, [alt_c1], ["mainonly"])
    assert "mainonly" not in all_tags(store)  # inactive main's tag does NOT leak!

    # Diff main -> plan-b shows root rename, notes, sheet cell change, added child Task B, modified Task A!
    brs = {b.name: b for b in V.list_branches(store, proj)}
    diff = V.diff_branches(store, proj, brs["main"].id, b_alt)
    assert not diff.is_empty
    statuses = {(n.path, n.status) for n in diff.nodes}
    assert ("Task B", "added") in statuses
    root_nd = diff.nodes[0]
    assert root_nd.old_name == "Project" and root_nd.new_name == "Project (Stretch)"
    assert any(fd.sheet_cells and any(sc.coord == "A1" and sc.old_raw == "100" and sc.new_raw == "500" for sc in fd.sheet_cells)
               for fd in root_nd.field_diffs)

    # Switch back to main -> original c1 is live again with exact same ID!
    V.switch_branch(store, proj, brs["main"].id)
    assert store.index.is_live(c1)
    assert not store.index.is_live(alt_c2)
    assert store.index.get(proj).name == "Project"
    assert store.index.children(proj) == [c1]
    assert {r.field: r.value for r in rollups(store, proj)}["Cost"] == 100
    assert "mainonly" in all_tags(store)
    assert check(store) == []

    # Undo switch -> back on plan-b! Redo switch -> back on main!
    assert store.undo() == "Switch branch to 'main'"
    assert V.active_branch_name(store, proj) == "plan-b"
    assert store.index.is_live(alt_c2) and not store.index.is_live(c1)
    assert store.redo() == "Switch branch to 'main'"
    assert V.active_branch_name(store, proj) == "main"
    assert store.index.is_live(c1) and not store.index.is_live(alt_c2)
    assert check(store) == []


def test_nested_branches_promote_fork_delete_and_purge_undo(store):
    p = ops.create_node(store, "Parent")
    c = ops.create_node(store, "Child", p)
    gc = ops.create_node(store, "Grandchild", c)

    # Create nested branch on Child while Parent is on main
    V.create_branch(store, c, "c-draft", switch=True)
    ops.rename_node(store, c, "Child (Draft)")
    ops.create_node(store, "DraftGC", c)

    # Create branch on Parent -> clones Child (with its nested branches!) and switches Parent
    p_alt = V.create_branch(store, p, "p-alt", switch=True)
    ops.rename_node(store, p, "Parent (Alt)")
    assert not store.index.is_live(c)
    assert check(store) == []

    # Switch Parent back to main -> Child is live again WITH its nested branch still intact!
    p_brs = {b.name: b for b in V.list_branches(store, p)}
    V.switch_branch(store, p, p_brs["main"].id)
    assert store.index.is_live(c)
    assert V.active_branch_name(store, c) == "c-draft"
    c_brs = {b.name: b for b in V.list_branches(store, c)}
    V.switch_branch(store, c, c_brs["main"].id)
    assert store.index.get(c).name == "Child"
    assert store.index.is_live(gc)
    assert check(store) == []

    # Fork p-alt to sibling copy
    sib_id = V.fork_branch_to_sibling(store, p_alt)
    assert store.index.get(sib_id).name == "Parent (Alt) (p-alt)"
    assert check(store) == []

    # Rename & Promote p-alt to main (auto-snapshots old main!)
    V.rename_branch(store, p_alt, "p-winner")
    before_promote = dump(store)
    snap_id = V.promote_branch(store, p_alt)
    assert store.index.get(p).name == "Parent (Alt)"
    assert V.list_branches(store, p) == []  # back to clean unbranched main!
    assert any(s.id == snap_id and "Before promoting" in s.label for s in V.list_node_snapshots(store, p))
    assert check(store) == []

    # Undo promote restores exact pre-promote DB state (including p-winner and main)!
    assert store.undo().startswith("Promote branch")
    assert dump(store) == before_promote
    assert check(store) == []

    # Delete inactive branch p-winner -> undo restores it!
    before_del = dump(store)
    V.delete_branch(store, p_alt)
    assert V.list_branches(store, p) == []
    assert store.undo().startswith("Delete branch")
    assert dump(store) == before_del
    assert check(store) == []

    # Trash & Purge Parent (with branches + nested branches + snapshots) -> undo restores EVERYTHING!
    ops.trash_nodes(store, [p])
    before_purge = dump(store)
    ops.purge_nodes(store, [p])
    assert p not in store.index
    assert check(store) == []
    assert store.undo().startswith("Purge")
    assert dump(store) == before_purge
    assert check(store) == []


def test_branch_validation_errors(store):
    n = ops.create_node(store, "N")
    b = V.create_branch(store, n, "dev", switch=True)
    with pytest.raises(NameConflictError):
        V.create_branch(store, n, "DEV")
    with pytest.raises(ValidationError):
        V.delete_branch(store, b)  # active!
    main_b = [x for x in V.list_branches(store, n) if x.name == "main"][0]
    with pytest.raises(ValidationError):
        V.rename_branch(store, main_b.id, "master")
    with pytest.raises(ValidationError):
        V.delete_branch(store, main_b.id)


# =============================================================================
# Core: Node Snapshots & Whole-DB Snapshots (Restore + Undo + Redo + Diff)
# =============================================================================

def test_node_snapshot_diff_and_all_three_restore_modes(store):
    root = ops.create_node(store, "Plan")
    ops.set_notes(store, root, "Line 1\nLine 2")
    ch = ops.create_node(store, "Step 1", root)
    sh_did = ops.add_field_def(store, "node", root, "Numbers", Kind.SPREADSHEET)
    ops.update_sheet(store, root, sh_did, Sheet.empty().set_cell(0, 0, "10"))
    bm = ops.set_bookmark(store, ch, letter="s", name="Step1")

    sid = V.create_node_snapshot(store, root, "v1")
    # Modify root, notes, sheet, rename ch, add ch2
    ops.set_notes(store, root, "Line 1\nLine 2 edited")
    ops.update_sheet(store, root, sh_did, Sheet.empty().set_cell(0, 0, "99").set_cell(0, 1, "5"))
    ops.rename_node(store, ch, "Step 1 renamed")
    ch2 = ops.create_node(store, "Step 2", root)

    diff = V.diff_node_snapshot(store, sid)
    assert not diff.is_empty
    assert any(n.path == "Step 2" and n.status == "added" for n in diff.nodes)
    assert any("Line 2 edited" in ln for ln in diff.nodes[0].notes_diff)
    assert any(fd.sheet_cells and len(fd.sheet_cells) == 2 for fd in diff.nodes[0].field_diffs)

    # Mode 1: Restore as sibling copy
    copy_id = V.restore_node_snapshot(store, sid, mode="copy")
    assert store.index.get(copy_id).name == "Plan (v1)"
    assert len(store.index.children(copy_id)) == 1
    assert check(store) == []

    # Mode 2: Restore into new branch
    bid = V.restore_node_snapshot(store, sid, mode="branch", branch_name="from-v1")
    assert V.active_branch_name(store, root) == "from-v1"
    assert store.get("node", root)["notes"] == "Line 1\nLine 2"
    assert ops.node_values(store, root)[ops.spreadsheet_fields(store, root)[0].id].get_raw(0, 0) == "10"
    # Switch back to main
    main_b = [b for b in V.list_branches(store, root) if b.name == "main"][0]
    V.switch_branch(store, root, main_b.id)
    assert store.index.is_live(ch2)

    # Mode 3: Restore in place (preserves ch's ID + bookmark, removes ch2, undoable!)
    before_restore = dump(store)
    V.restore_node_snapshot(store, sid, mode="inplace")
    assert store.get("node", root)["notes"] == "Line 1\nLine 2"
    assert store.index.children(root) == [ch]
    assert store.index.get(ch).name == "Step 1"
    assert store.get("bookmark", bm)["node_id"] == ch
    assert ops.node_values(store, root)[sh_did].get_raw(0, 0) == "10"
    assert check(store) == []

    # Undo restore brings back ch2 and edited notes!
    assert store.undo().startswith("Restore snapshot")
    assert dump(store) == before_restore
    assert store.index.is_live(ch2)
    assert check(store) == []

    # Delete snapshot (referenced by branch base_snapshot_id) works cleanly & is undoable!
    V.delete_node_snapshot(store, sid)
    assert V.list_node_snapshots(store, root) == [] or all(s.id != sid for s in V.list_node_snapshots(store, root))
    assert store.undo().startswith("Delete snapshot")
    assert any(s.id == sid for s in V.list_node_snapshots(store, root))
    assert check(store) == []


def test_whole_db_snapshot_diff_restore_undo_redo_and_readonly(tmp_path):
    p = tmp_path / "snap.db"
    s = Store.open(p)
    try:
        t_todo = ops.create_type(s, "Todo")
        a = ops.create_node(s, "Alpha", type_id=t_todo)
        b = ops.create_node(s, "Beta", a)
        sh_did = ops.add_field_def(s, "node", a, "Sheet", Kind.SPREADSHEET)
        ops.update_sheet(s, a, sh_did, Sheet.empty().set_cell(0, 0, "10"))
        V.create_branch(s, a, "draft", switch=True)
        ops.rename_node(s, a, "Alpha Draft")
        # Make an undone action so we verify create_db_snapshot doesn't wipe redo!
        ops.create_node(s, "Ephemeral")
        s.undo()
        assert s.can_redo()

        snap1 = V.create_db_snapshot(s, "Baseline")
        assert s.can_redo()  # untouched!
        base_dump = dump(s)

        # Mutate DB heavily: new type, new node, edit sheet, delete b
        t_extra = ops.create_type(s, "Extra")
        ops.create_node(s, "Gamma", type_id=t_extra)
        ops.update_sheet(s, a, ops.spreadsheet_fields(s, a)[0].id, Sheet.empty().set_cell(0, 0, "999"))

        d = V.diff_db_snapshot(s, snap1)
        assert not d.is_empty
        assert d.types_added == ["Extra"]
        assert any(n.path == "Gamma" and n.status == "added" for n in d.subtree_diff.nodes)

        mutated_dump = dump(s)
        safety_id = V.restore_db_snapshot(s, snap1, auto_snapshot=True)
        assert safety_id is not None
        assert len(V.list_db_snapshots(s)) == 2  # Baseline + safety snapshot preserved!
        assert dump(s) == base_dump
        assert check(s) == []

        # Undo the whole-DB restore -> back to mutated state!
        assert s.undo() == "Restore DB snapshot 'Baseline'"
        assert dump(s) == mutated_dump
        assert check(s) == []

        # Redo -> back to Baseline!
        assert s.redo() == "Restore DB snapshot 'Baseline'"
        assert dump(s) == base_dump
        assert check(s) == []

        # Delete safety snapshot
        V.delete_db_snapshot(s, safety_id)
        assert len(V.list_db_snapshots(s)) == 1
    finally:
        s.close()

    # Read-only store rejects DB snapshot mutations
    ro = Store.open(p, readonly=True)
    try:
        assert len(V.list_db_snapshots(ro)) == 1
        with pytest.raises(ReadOnlyError):
            V.create_db_snapshot(ro, "nope")
        with pytest.raises(ReadOnlyError):
            V.restore_db_snapshot(ro, snap1)
    finally:
        ro.close()


# =============================================================================
# TUI End-to-End Tests
# =============================================================================

def test_tui_branches_snapshots_diff_and_db_snapshots(store):
    n = ops.create_node(store, "Roadmap")
    ops.create_node(store, "Q1", n)

    async def s(ui):
        # 1. Open Branches screen via 'g b', create 'alt' branch
        await ui.press("g", "b")
        assert ui.screen_name == "NodeBranchesScreen"
        await ui.press("a")
        await ui.type("alt")
        await ui.press("enter")
        assert V.active_branch_name(ui.store, n) == "alt"
        # Back to Tree -> branch badge appears on node row!
        await ui.press("q")
        assert ui.screen_name == "TreeScreen"
        assert "⎇ alt" in ui.screen.tree.get_row(0).plain

        # 2. Details screen shows Branch row and opens Snapshots via 's'
        await ui.press("e")
        assert ui.screen_name == "DetailsScreen"
        assert any("⎇ alt" in r.text.plain for r in ui.screen.rows)
        await ui.press("s")
        assert ui.screen_name == "NodeSnapshotsScreen"
        await ui.press("a")
        await ui.type("before-edit")
        await ui.press("enter")
        assert len(V.list_node_snapshots(ui.store, n)) >= 1
        # Open DiffScreen on snapshot
        await ui.press("enter")
        assert ui.screen_name == "DiffScreen"
        await ui.press("q")
        await ui.press("q")  # back to Details
        await ui.press("q")  # back to Tree

        # 3. Whole-DB Snapshots screen via 'g S'
        await ui.press("g", "S")
        assert ui.screen_name == "DbSnapshotsScreen"
        await ui.press("a")
        await ui.type("db-v1")
        await ui.press("enter")
        assert len(V.list_db_snapshots(ui.store)) == 1
        await ui.press("enter")
        assert ui.screen_name == "DiffScreen"
        await ui.press("q")
        await ui.press("q")

        # 4. Command palette :snapshot and :dbsnapshot
        await ui.cmd("snapshot quick-snap")
        assert any(x.label == "quick-snap" for x in V.list_node_snapshots(ui.store, n))
        await ui.cmd("dbsnapshot quick-db")
        assert len(V.list_db_snapshots(ui.store)) == 2

    run_ui(store, s)


# =============================================================================
# Web API + Real Chrome Playwright E2E Tests
# =============================================================================

def test_web_api_branches_snapshots_and_diffs(store):
    n = ops.create_node(store, "Budget")
    ops.create_node(store, "Rent", n)
    sh_did = ops.add_field_def(store, "node", n, "Calc", Kind.SPREADSHEET)
    ops.update_sheet(store, n, sh_did, Sheet.empty().set_cell(0, 0, "1000"))

    def push(c, op_type, payload, op_id, ts="2030-01-01T00:00:01Z"):
        return c.post(
            "/api/sync/push",
            json={"client_id": "ver-test", "ops": [{"op_id": op_id, "type": op_type, "ts": ts, "payload": payload}]},
            headers=SYNC_HDR,
        )

    with TestClient(create_app(store)) as c:
        # Take node snapshot
        r = push(c, "node_snapshot.create", {"temp_id": -1, "node_id": n, "label": "initial"}, "v1", "2030-01-01T00:00:01Z")
        assert r.status_code == 200 and r.json()["ok"] is True
        snaps = V.list_node_snapshots(store, n)
        assert len(snaps) == 1

        # Create branch 'stretch'
        r = push(c, "branch.create", {"temp_id": -2, "node_id": n, "name": "stretch", "switch": True}, "v2", "2030-01-01T00:00:02Z")
        assert r.status_code == 200
        # Full snapshot includes active branch 'stretch'
        snap = c.get("/api/sync/full").json()
        assert any(b["name"] == "stretch" and b["is_active"] == 1 for b in snap["tables"]["node_branch"])

        # Edit sheet on stretch branch and check branch diff contains cell diff
        stretch_did = ops.spreadsheet_fields(store, n)[0].id
        ops.update_sheet(store, n, stretch_did, Sheet.empty().set_cell(0, 0, "2000"))
        brs = {b.name: b for b in V.list_branches(store, n)}
        diff = V.diff_branches(store, n, brs["main"].id, brs["stretch"].id)
        assert any(sc.coord == "A1" and sc.old_raw == "1000" and sc.new_raw == "2000"
                   for nd in diff.nodes for fc in nd.field_diffs for sc in fc.sheet_cells)

        # Node snapshot diff
        sdiff = V.diff_node_snapshot(store, snaps[0].id)
        assert not sdiff.is_empty

        # Promote stretch -> main
        r = push(c, "branch.promote", {"branch_id": brs["stretch"].id}, "v3", "2030-01-01T00:00:03Z")
        assert r.status_code == 200
        assert V.list_branches(store, n) == []

        # DB snapshot: create, list, diff, restore, undo
        r = push(c, "db_snapshot.create", {"temp_id": -3, "label": "web-db-v1"}, "v4", "2030-01-01T00:00:04Z")
        assert r.status_code == 200
        snap2 = c.get("/api/sync/full").json()
        assert any(s["label"] == "web-db-v1" for s in snap2["tables"]["db_snapshot"])
        db_sid = V.list_db_snapshots(store)[0].id
        ops.create_node(store, "AfterSnap")
        assert not V.diff_db_snapshot(store, db_sid).is_empty
        r = push(c, "db_snapshot.restore", {"snapshot_id": db_sid, "auto_snapshot": True}, "v5", "2030-01-01T00:00:05Z")
        assert r.status_code == 200
        assert "AfterSnap" not in [store.index.get(i).name for i in store.index.walk()]
        # Undo restores AfterSnap!
        push(c, "undo", {}, "v6", "2030-01-01T00:00:06Z")
        assert "AfterSnap" in [store.index.get(i).name for i in store.index.walk()]


def test_versioning_edge_cases_query_conflict_cross_node_and_complex_db_restore(tmp_path):
    from treenode.core.query import run_query
    from treenode.core.store import ConflictError

    p = tmp_path / "edge.db"
    a = Store.open(p, session="a")
    b = Store.open(p, session="b")
    try:
        # 1. Querying Kind.SPREADSHEET with comparison ops never crashes with TypeError
        n = ops.create_node(a, "SNode")
        sh = ops.add_field_def(a, "node", n, "Calc", Kind.SPREADSHEET)
        ops.update_sheet(a, n, sh, Sheet.empty().set_cell(0, 0, "10"))
        assert run_query(a, 'Calc>"{}"') == []
        assert run_query(a, 'Calc<"{}"') == []
        assert run_query(a, 'Calc~"10"') == [n]

        # 2. Restoring same snapshot to branch twice without explicit name auto-disambiguates
        sid = V.create_node_snapshot(a, n, "base")
        b1 = V.restore_node_snapshot(a, sid, mode="branch")
        b2 = V.restore_node_snapshot(a, sid, mode="branch")
        assert b1 != b2
        assert len({x.name for x in V.list_branches(a, n)}) == 3

        # 3. Concurrent move + ancestor branch switch refuses conflicting undo
        par = ops.create_node(a, "Par")
        k1 = ops.create_node(a, "K1", par)
        k2 = ops.create_node(a, "K2", par)
        ops.shift_nodes(a, [k2], -1)  # a reorders K2
        b.sync()
        V.create_branch(b, par, "b-alt", switch=True)  # b stashes K1, K2 into main!
        with pytest.raises(ConflictError):
            a.undo()
        assert check(a) == []

        # 4. Sync snapshot exposes inactive branch membership & rejects unknown branch/snapshot ops
        other = ops.create_node(a, "Other")
        with TestClient(create_app(a)) as c:
            snap = c.get("/api/sync/full").json()
            k1_row = next(r for r in snap["tables"]["node"] if r["id"] == k1)
            assert k1_row["branch_id"] is not None
            r_bad = c.post(
                "/api/sync/push",
                json={"client_id": "v-bad", "ops": [
                    {"op_id": "b1", "type": "branch.delete", "ts": "2030-01-01T00:00:01Z", "payload": {"branch_id": 99999}},
                    {"op_id": "s1", "type": "node_snapshot.delete", "ts": "2030-01-01T00:00:02Z", "payload": {"snapshot_id": 99999}},
                ]},
                headers=SYNC_HDR,
            )
            assert r_bad.status_code == 200
            assert all(res["status"] in ("lww_skipped", "error") for res in r_bad.json()["results"])

        # 5. Complex DB snapshot restore with nested branches + node_link + child_type_id + undo/redo
        t1 = ops.create_type(a, "ProjectType")
        ops.set_type_child_type(a, t1, t1)
        lnk = ops.add_field_def(a, "node", par, "See", Kind.NODE_LINK)
        ops.set_field_value(a, par, lnk, other)
        db_s = V.create_db_snapshot(a, "ComplexSnap")
        snap_dump = dump(a)
        # Mutate heavily including another nested branch
        c_new = ops.create_node(a, "NestedOwner", par, type_id=t1)
        V.create_branch(a, c_new, "deep-b", switch=True)
        ops.create_node(a, "DeepChild", c_new)
        mut_dump = dump(a)
        V.restore_db_snapshot(a, db_s, auto_snapshot=True)
        assert dump(a) == snap_dump
        assert check(a) == []
        assert a.undo() == "Restore DB snapshot 'ComplexSnap'"
        assert dump(a) == mut_dump
        assert check(a) == []
        assert a.redo() == "Restore DB snapshot 'ComplexSnap'"
        assert dump(a) == snap_dump
        assert check(a) == []
    finally:
        a.close()
        b.close()


@pytest.mark.skipif(CHROME is None, reason="needs Chrome")
def test_browser_branches_and_snapshots_e2e(tmp_path):
    import uvicorn
    from playwright.sync_api import sync_playwright

    db = tmp_path / "e2e_ver.db"
    seed = Store.open(db)
    nid = ops.create_node(seed, "Launch")
    ops.create_node(seed, "Milestone 1", nid)
    seed.close()

    web_store = Store.open(db, session="web")
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(create_app(web_store), host="127.0.0.1",
                                        port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)

    base = f"http://127.0.0.1:{port}"
    errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            pg = browser.new_page(viewport={"width": 1280, "height": 900})
            pg.on("pageerror", lambda e: errors.append(str(e)))
            pg.on("dialog", lambda d: d.accept())

            # 1. Open node Details, create branch 'plan-b'
            pg.goto(f"{base}/node/{nid}")
            pg.wait_for_selector("[data-versioning]")
            pg.fill("input[aria-label='new branch name']", "plan-b")
            pg.click("button:has-text('New branch')")
            pg.wait_for_selector("[data-versioning] .badge:has-text('⎇ plan-b')")

            # Add child on plan-b & take node snapshot
            pg.fill("input[placeholder='New child']", "Plan B Extra")
            pg.click("button:has-text('Add child')")
            pg.wait_for_selector("a:has-text('Plan B Extra')")

            # Diff plan-b vs main inline
            pg.click("[data-versioning] button:has-text('Diff')")
            pg.wait_for_selector("[data-diff-view]")
            assert "Plan B Extra" in pg.inner_text("[data-diff-view]")

            # Tree shows ⎇ plan-b badge
            pg.click("button[aria-label='Tree']")
            pg.wait_for_selector("#tree .badge:has-text('⎇ plan-b')")

            # 2. Whole-DB Snapshots from navbar button
            pg.click("button[aria-label='Snapshots']")
            pg.wait_for_selector("input[aria-label='snapshot label']")
            pg.fill("input[aria-label='snapshot label']", "Milestone DB")
            pg.click("button:has-text('Take DB snapshot')")
            pg.wait_for_selector("td:has-text('Milestone DB')")

            # Add a node, diff DB snapshot, restore DB snapshot, then Undo!
            pg.click("button[aria-label='Tree']")
            pg.wait_for_selector("#tree")
            pg.fill("input[aria-label='new top-level node']", "Temporary Node")
            pg.click("button[aria-label='Add node']")
            pg.wait_for_selector("#tree a:has-text('Temporary Node')")

            pg.click("button[aria-label='Snapshots']")
            pg.wait_for_selector("td:has-text('Milestone DB')")
            pg.click("tr:has-text('Milestone DB') button:has-text('Diff')")
            pg.wait_for_selector("[data-diff-view]")
            assert "Temporary Node" in pg.inner_text("[data-diff-view]")

            pg.click("tr:has-text('Milestone DB') button:has-text('Restore')")
            pg.wait_for_selector("td:has-text('Before restore: Milestone DB')")
            pg.click("button[aria-label='Tree']")
            pg.wait_for_selector("#tree")
            assert pg.locator("#tree a:has-text('Temporary Node')").count() == 0

            # Undo DB restore brings Temporary Node right back!
            pg.click("[aria-label='Undo']")
            pg.wait_for_selector("#tree a:has-text('Temporary Node')")

            assert errors == []
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        web_store.close()
