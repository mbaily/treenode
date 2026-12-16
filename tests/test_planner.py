"""Tests for the hashtag-based Context / Batch Planner (schema v16)."""

from __future__ import annotations

import json
import sqlite3

import pytest

from treenode.core import ops, sync, versioning
from treenode.core.planner import (
    evaluate_planner,
    item_fingerprint,
    load_planner_config,
    load_planner_contexts,
    load_planner_profiles,
    load_planner_session,
    normalize_place_name,
    planner_state_key,
    remap_planner_session_dict,
)
from treenode.core.store import Store
from treenode.db.schema import SCHEMA_VERSION, ensure_schema
from treenode.io import export_text, import_text


def _make_task_type(store: Store) -> int:
    tid = ops.create_type(store, "Task")
    ops.add_field_def(store, "type", tid, "done", "checkbox")
    return tid


def test_all_matching_groups_share_one_task_across_pins_visits_and_completion(store):
    a = ops.save_planner_context(store, "A", ["a"], pinned=True)
    b = ops.save_planner_context(store, "B", ["b"], pinned=True)
    both = ops.save_planner_context(store, "Both", ["a", "b"], cost=10)
    nid = ops.create_node(store, "Milk #a #b", type_id=_make_task_type(store))

    def matches():
        plan = evaluate_planner(store)
        assert not plan.alternatives
        assert plan.covered_count == plan.total_active == 1
        return [st.context_id for st in plan.stops for item in st.items if item.node_id == nid]

    assert load_planner_config(store).display_mode == "all"
    assert matches() == [a, b, both]
    visits = {}
    for ctx, expected in [(a, [b, both]), (b, [both]), (both, [a, b, both])]:
        visits[f"ctx:{ctx}"] = {"item_ids": [f"node:{nid}"]}
        ops.set_planner_session(store, {"visits": visits})
        assert matches() == expected
    assert all(st.return_visit for st in evaluate_planner(store).stops)

    ops.set_field_value(store, nid, ops.checkbox_states(store, nid)[0][0].id, "true")
    result = evaluate_planner(store)
    assert result.total_active == 0
    assert not result.stops
    assert [it.node_id for it in result.completed] == [nid]


def test_ordered_steps_keep_every_matching_context(store):
    ops.save_planner_context(store, "A", ["a"])
    ops.save_planner_context(store, "B", ["b"])
    ops.save_planner_context(store, "C", ["c"])
    nid = ops.create_node(store, "Collect #a #b -> deliver #c -> return #a #b")
    plan = evaluate_planner(store)
    assert plan.covered_count == plan.total_active == 1
    assert [(st.name, it.leg.index) for st in plan.stops for it in st.items] == [
        ("A", 0), ("B", 0), ("C", 1), ("A", 2), ("B", 2),
    ]
    ops.set_planner_session(store, {"legs_done": {str(nid): 1}})
    assert [(st.name, it.leg.active) for st in evaluate_planner(store).stops for it in st.items] == [
        ("C", True), ("A", False), ("B", False),
    ]


def test_weighted_set_cover_and_reverse_pruning():
    s = Store.memory()
    try:
        ops.set_planner_config(s, {"display_mode": "optimised"})
        # Context A (cost 1) covers #a, #b; B (cost 1) covers #b, #c; C (cost 5) covers #a, #b, #c
        ops.save_planner_context(s, "Cheap1", ["a", "b"], cost=1.0)
        ops.save_planner_context(s, "Cheap2", ["b", "c"], cost=1.0)
        ops.save_planner_context(s, "ExpensiveAll", ["a", "b", "c"], cost=5.0)
        ops.create_node(s, "Item 1 #a")
        ops.create_node(s, "Item 2 #b")
        ops.create_node(s, "Item 3 #c")

        res = evaluate_planner(s)
        # Weighted greedy: Cheap1 (2/1=2) beats ExpensiveAll (3/5=0.6), then Cheap2 (1/1=1) beats ExpensiveAll (1/5=0.2)
        assert [st.name for st in res.stops] == ["Cheap1", "Cheap2"]
        assert res.covered_count == 3
        assert res.total_active == 3
        assert len(res.alternatives) == 1
        assert res.alternatives[0].name == "ExpensiveAll"
        # Disjoint assignment: Item 2 (#b) appears only once
        all_keys = [it.item_key for st in res.stops for it in st.items]
        assert len(all_keys) == len(set(all_keys)) == 3
    finally:
        s.close()


def test_aliases_implies_dag_and_cycles():
    s = Store.memory()
    try:
        ops.save_planner_context(s, "WooliesLocal", ["woolies"])
        ops.save_planner_context(s, "Bunnings", ["bunnings"])
        ops.set_planner_config(s, {
            "aliases": {"woolies": "woolworths", "woolworth": "woolworths", "cyca": "cycb", "cycb": "cyca"},
            "implies": {"woolworths": ["supermarket"], "supermarket": ["groceries"], "groceries": ["supermarket"]},
        })
        ops.create_node(s, "Milk #groceries")
        ops.create_node(s, "Bread #woolworth")
        ops.create_node(s, "Screws #bunnings")

        res = evaluate_planner(s)
        by_name = {st.name: [it.name for it in st.items] for st in res.stops}
        assert by_name["WooliesLocal"] == ["Milk #groceries", "Bread #woolworth"]
        assert by_name["Bunnings"] == ["Screws #bunnings"]
        assert "supermarket" in res.recognised_tags
        assert "groceries" in res.recognised_tags
    finally:
        s.close()


def test_tree_inheritance_shadowing_and_completed_parent():
    s = Store.memory()
    try:
        task_tid = _make_task_type(s)
        ops.save_planner_context(s, "Coles", ["coles"])
        ops.save_planner_context(s, "Woolworths", ["woolworths"])
        ops.set_planner_config(s, {
            "display_mode": "optimised",
            "implies": {"coles": ["supermarket"], "woolworths": ["supermarket"]},
        })

        shopping = ops.create_node(s, "Shopping #supermarket", type_id=task_tid)
        milk = ops.create_node(s, "Milk #urgent", parent_id=shopping, type_id=task_tid)
        bread = ops.create_node(s, "Bread #woolworths", parent_id=shopping, type_id=task_tid)

        res = evaluate_planner(s)
        # Woolworths covers both Milk (via #supermarket) and Bread (#woolworths) in 1 stop!
        assert [st.name for st in res.stops] == ["Woolworths"]
        milk_item = next(it for it in res.stops[0].items if it.node_id == milk)
        bread_item = next(it for it in res.stops[0].items if it.node_id == bread)
        assert milk_item.inherited_from == shopping
        assert bread_item.inherited_from is None  # shadowed parent tag!

        # Completing the parent list hides inherited items, keeps overridden items
        cb_def = ops.checkbox_states(s, shopping)[0][0].id
        ops.set_field_value(s, shopping, cb_def, "true")
        res2 = evaluate_planner(s)
        covered_nids = [it.node_id for st in res2.stops for it in st.items]
        assert milk not in covered_nids
        assert bread in covered_nids
    finally:
        s.close()


def test_three_state_visit_revisit_exhausted_lattice():
    s = Store.memory()
    try:
        ops.set_planner_config(s, {"display_mode": "optimised"})
        c1 = ops.save_planner_context(s, "Shop A", ["supermarket"])
        c2 = ops.save_planner_context(s, "Shop B", ["supermarket"])
        n1 = ops.create_node(s, "Eggs #supermarket")

        r1 = evaluate_planner(s)
        assert [st.key for st in r1.stops] == [f"ctx:{c1}"]
        assert not r1.stops[0].return_visit

        # Visit Shop A with Eggs still open -> shifts to Shop B
        ops.set_planner_session(s, {"visits": {f"ctx:{c1}": {"item_ids": [f"node:{n1}"], "exhausted_ids": []}}})
        r2 = evaluate_planner(s)
        assert [st.key for st in r2.stops] == [f"ctx:{c2}"]
        assert not r2.stops[0].return_visit

        # Visit Shop B too -> nowhere fresh left -> Shop A returns as Revisit (tier 2)
        ops.set_planner_session(s, {
            "visits": {
                f"ctx:{c1}": {"item_ids": [f"node:{n1}"], "exhausted_ids": []},
                f"ctx:{c2}": {"item_ids": [f"node:{n1}"], "exhausted_ids": []},
            }
        })
        r3 = evaluate_planner(s)
        assert len(r3.stops) == 1
        assert r3.stops[0].return_visit is True

        # Exhaust both -> Eggs moves to unmatched
        ops.set_planner_session(s, {
            "visits": {
                f"ctx:{c1}": {"item_ids": [f"node:{n1}"], "exhausted_ids": [f"node:{n1}"]},
                f"ctx:{c2}": {"item_ids": [f"node:{n1}"], "exhausted_ids": [f"node:{n1}"]},
            }
        })
        r4 = evaluate_planner(s)
        assert r4.stops == ()
        assert [it.node_id for it in r4.unmatched] == [n1]
    finally:
        s.close()


def test_ordered_step_chains_and_cycle_unrolling():
    s = Store.memory()
    try:
        ca = ops.save_planner_context(s, "Place A", ["a"])
        cb = ops.save_planner_context(s, "Place B", ["b"])
        # Cycle: A -> B -> A forces a Pass 2 repeat visit of Place A
        ops.create_node(s, "Carry box #a -> #b -> #a")

        res = evaluate_planner(s)
        keys = [st.key for st in res.stops]
        assert keys == [f"ctx:{ca}", f"ctx:{cb}", f"ctx:{ca}~visit2"]
        assert res.stops[2].repeat_of == f"ctx:{ca}"
        assert res.stops[2].visit_number == 2
        assert res.stops[0].items[0].leg is not None and res.stops[0].items[0].leg.active is True
        assert res.stops[1].items[0].leg is not None and res.stops[1].items[0].leg.active is False
        assert res.covered_count == 1
    finally:
        s.close()


def test_flexible_tags_place_merging_scope_query_and_prefix():
    s = Store.memory()
    try:
        ops.save_planner_context(s, "Hawker St", ["ctx/hawker"])
        ops.set_planner_config(s, {
            "scope_query": "#active",
            "tag_prefix": "ctx/",
            "flexible_tags": ["ctx/errand"],
        })
        n1 = ops.create_node(s, "Post parcel #ctx/errand #active")
        n2 = ops.create_node(s, "Ignored inactive #ctx/errand")
        n3 = ops.create_node(s, "Non-prefix tag #errand #active")

        r1 = evaluate_planner(s)
        assert [it.node_id for it in r1.needs_assignment] == [n1]
        assert n2 not in [it.node_id for it in r1.needs_assignment]
        assert n3 not in [it.node_id for it in r1.needs_assignment]

        # Assign "hawker st." -> merges into saved context "Hawker St" via normalized name!
        assert normalize_place_name("Hawker St.") == normalize_place_name("hawker st")
        ops.set_planner_session(s, {"assignments": {f"node:{n1}": "hawker st."}})
        r2 = evaluate_planner(s)
        assert r2.needs_assignment == ()
        assert len(r2.stops) == 1
        assert r2.stops[0].name == "Hawker St"
        assert r2.stops[0].context_id is not None
    finally:
        s.close()


def test_dismiss_until_edited_resurrects_on_change():
    s = Store.memory()
    try:
        ops.save_planner_context(s, "Office", ["office"])
        n1 = ops.create_node(s, "Print form #office")
        r1 = evaluate_planner(s)
        fp = r1.stops[0].items[0].fingerprint

        ops.set_planner_session(s, {"dismissed": {str(n1): fp}})
        r2 = evaluate_planner(s)
        assert r2.stops == ()
        assert [it.node_id for it in r2.dismissed] == [n1]

        # Editing the node changes its fingerprint -> automatically resurrects!
        ops.rename_node(s, n1, "Print 2 forms #office")
        r3 = evaluate_planner(s)
        assert len(r3.stops) == 1
        assert r3.stops[0].items[0].node_id == n1
        assert r3.dismissed == ()
    finally:
        s.close()


def test_schema_v15_to_v16_migration_json_export_snapshot_and_sync(tmp_path):
    # 1. Create a v15 DB and migrate to v16
    db_path = tmp_path / "legacy15.db"
    s0 = Store.open(db_path)
    s0.conn.execute("DROP TABLE planner_context")
    s0.conn.execute("DROP TABLE planner_state")
    s0.conn.execute("UPDATE meta SET value = '15' WHERE key = 'schema_version'")
    s0.close()

    conn = sqlite3.connect(db_path)
    ensure_schema(conn, readonly=False)
    assert conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == str(SCHEMA_VERSION)
    conn.close()

    # 2. Populate planner data, test JSON round-trip and DB snapshot restore
    s = Store.open(db_path)
    try:
        cid = ops.save_planner_context(s, "Town", ["coles", "kmart"], cost=2.5, pinned=True)
        ops.set_planner_config(s, {
            "scope_query": "is:root",
            "aliases": {"woolies": "woolworths"},
            "implies": {"coles": ["supermarket"]},
            "flexible_tags": ["errand"],
            "muted_tags": ["ikea"],
        })
        nid = ops.create_node(s, "Milk #supermarket")
        ops.set_planner_session(s, {"paused_nodes": [nid]})

        # Full-fidelity JSON export & re-import into fresh DB
        exported = export_text(s, "json")
        s2 = Store.memory()
        try:
            import_text(s2, "json", exported)
            assert json.loads(export_text(s2, "json"))["planner_contexts"] == json.loads(exported)["planner_contexts"]
            assert json.loads(export_text(s2, "json"))["planner_config"] == json.loads(exported)["planner_config"]
        finally:
            s2.close()

        # DB snapshot save & restore
        snap_id = versioning.create_db_snapshot(s, "before")
        ops.delete_planner_context(s, cid)
        assert s.read("SELECT * FROM planner_context") == []
        versioning.restore_db_snapshot(s, snap_id)
        assert len(s.read("SELECT * FROM planner_context")) == 1

        # Sync push with negative temp IDs remaps cleanly
        res = sync.apply_sync_ops(s, "c1", [
            {
                "op_id": "p1",
                "type": "planner_context.save",
                "ts": "2099-01-01T01:00:00.000001Z",
                "payload": {"temp_id": -10, "name": "Desk", "tags": ["code"], "cost": 0.5, "pinned": False},
            },
            {
                "op_id": "p2",
                "type": "node.create",
                "ts": "2099-01-01T01:00:00.000002Z",
                "payload": {"temp_id": -20, "name": "Ship #code", "parent_id": None, "type_id": 1},
            },
            {
                "op_id": "p3",
                "type": "planner_state.set_session",
                "ts": "2099-01-01T01:00:00.000003Z",
                "payload": {
                    "session": {
                        "order": ["ctx:-10"],
                        "paused_nodes": [-20],
                        "visits": {"ctx:-10": {"item_ids": ["node:-20"], "exhausted_ids": []}},
                    }
                },
            },
        ])
        assert res["ok"] is True
        new_cid = res["id_map"]["planner_context"]["-10"]
        new_nid = res["id_map"]["node"]["-20"]
        sess_row = json.loads(s.get("planner_state", "session:1")["value_json"])
        assert sess_row["order"] == [f"ctx:{new_cid}"]
        assert sess_row["paused_nodes"] == [new_nid]
        assert f"ctx:{new_cid}" in sess_row["visits"]
        assert sess_row["visits"][f"ctx:{new_cid}"]["item_ids"] == [f"node:{new_nid}"]
    finally:
        s.close()


def test_remap_planner_session_dict_direct():
    remapped = remap_planner_session_dict(
        {
            "order": ["ctx:-1", "ctx:-1~visit2", "place:park"],
            "visits": {"ctx:-1": {"item_ids": ["node:-5", "node:-6~leg2"], "exhausted_ids": ["node:-5"]}},
            "assignments": {"node:-7~leg1": "Park"},
            "legs_done": {"-6": 1},
            "paused_nodes": [-5, 9],
            "dismissed": {"-5": "abc"},
        },
        node_map={-5: 50, -6: 60, -7: 70},
        ctx_map={-1: 10},
    )
    assert remapped["order"] == ["ctx:10", "ctx:10~visit2", "place:park"]
    assert remapped["visits"] == {"ctx:10": {"item_ids": ["node:50", "node:60~leg2"], "exhausted_ids": ["node:50"]}}
    assert remapped["assignments"] == {"node:70~leg1": "Park"}
    assert remapped["legs_done"] == {"60": 1}
    assert remapped["paused_nodes"] == [50, 9]
    assert remapped["dismissed"] == {"50": "abc"}


def test_match_mode_all_requires_all_tags_and_respects_implies():
    """In match_mode='all', an item only matches a context if EVERY recognised tag is covered
    (unrecognised unrelated tags like #fun are still ignored)."""
    s = Store.memory()
    ops.save_planner_context(s, "Rainy Indoor", ["rainy", "indoor"])
    ops.save_planner_context(s, "Sunny Beach", ["sunny", "beach", "daylight"])
    ops.set_planner_config(s, {
        "match_mode": "all",
        "implies": {"beach": ["outdoor"]},
    })

    ops.create_node(s, "Swim #sunny #outdoor #daylight #fun")  # all 3 recognised covered by Sunny Beach (#fun ignored)
    ops.create_node(s, "Greenhouse #sunny #indoor")           # neither context covers BOTH #sunny and #indoor -> unmatched!
    ops.create_node(s, "Read #rainy #indoor")                 # all 2 covered by Rainy Indoor

    res = evaluate_planner(s)
    by_stop = {st.name: [it.display_name for it in st.items] for st in res.stops}
    assert by_stop == {
        "Rainy Indoor": ["Read #rainy #indoor"],
        "Sunny Beach": ["Swim #sunny #outdoor #daylight #fun"],
    }
    assert [it.display_name for it in res.unmatched] == ["Greenhouse #sunny #indoor"]

    # Switching back to match_mode='any' lets Greenhouse match via #sunny or #indoor
    ops.set_planner_config(s, {
        "match_mode": "any",
        "implies": {"beach": ["outdoor"]},
    })
    res_any = evaluate_planner(s)
    assert res_any.unmatched == ()
    all_planned = sorted(it.display_name for st in res_any.stops for it in st.items)
    assert all_planned == [
        "Greenhouse #sunny #indoor",
        "Greenhouse #sunny #indoor",
        "Read #rainy #indoor",
        "Swim #sunny #outdoor #daylight #fun",
    ]


def test_planner_profiles_isolation_crud_and_sync_remap():
    """Profiles isolate contexts, config, and sessions; temp IDs remap cleanly in one sync batch."""
    from treenode.errors import NameConflictError, ValidationError

    s = Store.memory()
    assert [p.name for p in load_planner_profiles(s)] == ["Default"]

    # Cannot delete the last remaining profile
    with pytest.raises(ValidationError):
        ops.delete_planner_profile(s, 1)

    pid2 = ops.create_planner_profile(s, "Activities")
    with pytest.raises(NameConflictError):
        ops.create_planner_profile(s, "activities")

    # Same context name is allowed in different profiles
    c1 = ops.save_planner_context(s, "Town", ["coles"], profile_id=1)
    c2 = ops.save_planner_context(s, "Town", ["sunny", "park"], profile_id=pid2)
    ops.save_planner_context(s, "Home", ["indoor"], profile_id=pid2)
    assert c1 != c2

    ops.set_planner_config(s, {"match_mode": "any"}, profile_id=1)
    ops.set_planner_config(s, {"match_mode": "all", "display_mode": "optimised"}, profile_id=pid2)

    ops.create_node(s, "Milk #coles")
    ops.create_node(s, "Picnic #sunny #park")
    ops.create_node(s, "Conservatory #sunny #indoor")

    r1 = evaluate_planner(s, profile_id=1)
    r2 = evaluate_planner(s, profile_id=pid2)
    assert [it.display_name for st in r1.stops for it in st.items] == ["Milk #coles"]
    assert [it.display_name for st in r2.stops for it in st.items] == ["Picnic #sunny #park"]
    assert [it.display_name for it in r2.unmatched] == ["Conservatory #sunny #indoor"]

    # JSON export/import round-trip preserves multiple profiles & configs
    exported = export_text(s, "json")
    s_imp = Store.memory()
    import_text(s_imp, "json", exported)
    assert [p.name for p in load_planner_profiles(s_imp)] == ["Default", "Activities"]
    p2_imp = [p.id for p in load_planner_profiles(s_imp) if p.name == "Activities"][0]
    assert load_planner_config(s_imp, profile_id=p2_imp).match_mode == "all"
    assert load_planner_config(s_imp, profile_id=p2_imp).display_mode == "optimised"
    assert load_planner_config(s_imp).display_mode == "all"
    assert [c.tags for c in load_planner_contexts(s_imp, profile_id=p2_imp)] == [("sunny", "park"), ("indoor",)]

    # DB snapshot restore preserves profiles
    snap_id = versioning.create_db_snapshot(s, "with-profiles")
    ops.rename_planner_profile(s, pid2, "Outdoor Fun")
    ops.delete_planner_profile(s, pid2)
    assert [p.name for p in load_planner_profiles(s)] == ["Default"]
    assert s.get("planner_state", planner_state_key("config", pid2)) is None

    versioning.restore_db_snapshot(s, snap_id, auto_snapshot=False)
    assert [p.name for p in load_planner_profiles(s)] == ["Default", "Activities"]
    assert load_planner_config(s, profile_id=pid2).match_mode == "all"

    # Sync batch with negative temp IDs for profile + context + config + session
    res = sync.apply_sync_ops(s, "phone", [
        {
            "op_id": "p1",
            "type": "planner_profile.create",
            "ts": "2099-01-01T02:00:00.000001Z",
            "payload": {"temp_id": -10, "name": "Work"},
        },
        {
            "op_id": "p2",
            "type": "planner_context.save",
            "ts": "2099-01-01T02:00:00.000002Z",
            "payload": {"temp_id": -20, "profile_id": -10, "name": "Deep Focus", "tags": ["deep", "quiet"], "cost": 1.0},
        },
        {
            "op_id": "p3",
            "type": "planner_state.set_config",
            "ts": "2099-01-01T02:00:00.000003Z",
            "payload": {"profile_id": -10, "config": {"match_mode": "all"}},
        },
        {
            "op_id": "p4",
            "type": "planner_state.set_session",
            "ts": "2099-01-01T02:00:00.000004Z",
            "payload": {"profile_id": -10, "session": {"order": ["ctx:-20"]}},
        },
    ])
    assert res["ok"] is True
    real_pid = res["id_map"]["planner_profile"]["-10"]
    real_cid = res["id_map"]["planner_context"]["-20"]
    assert load_planner_config(s, profile_id=real_pid).match_mode == "all"
    assert load_planner_session(s, profile_id=real_pid).order == (f"ctx:{real_cid}",)
    assert [c.id for c in load_planner_contexts(s, profile_id=real_pid)] == [real_cid]


def test_schema_v16_to_v17_migration(tmp_path):
    """Opening a schema v16 DB migrates planner_context + planner_state to profile 1 cleanly."""
    db = tmp_path / "v16.db"
    s = Store.open(db)
    s.close()

    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DROP TABLE planner_context")
    conn.execute("DROP TABLE planner_profile")
    conn.execute("""
        CREATE TABLE planner_context (
            id       INTEGER PRIMARY KEY,
            name     TEXT NOT NULL UNIQUE COLLATE NOCASE,
            tags     TEXT NOT NULL DEFAULT '[]',
            cost     REAL NOT NULL DEFAULT 1.0,
            position INTEGER NOT NULL,
            pinned   INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("INSERT INTO planner_context (id, name, tags, cost, position, pinned) VALUES (1, 'Shop', '[\"coles\"]', 1.5, 0, 1)")
    conn.execute("INSERT INTO planner_state (key, value_json) VALUES ('config', '{\"tag_prefix\":\"\"}')")
    conn.execute("INSERT INTO planner_state (key, value_json) VALUES ('session', '{\"order\":[\"ctx:1\"]}')")
    conn.execute("UPDATE meta SET value = '16' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    s2 = Store.open(db)
    try:
        assert s2.conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == str(SCHEMA_VERSION)
        ctxs = load_planner_contexts(s2, profile_id=1)
        assert len(ctxs) == 1 and ctxs[0].name == "Shop" and ctxs[0].profile_id == 1
        assert s2.get("planner_state", "config:1") is not None
        assert s2.get("planner_state", "session:1") is not None
        assert s2.get("planner_state", "config") is None
        assert s2.get("planner_state", "session") is None
        assert load_planner_session(s2, profile_id=1).order == ("ctx:1",)

        # Already-cached pre-v17 browser pulling incrementally since seq=0 gets a full snapshot
        # (because _migrate_16_to_17 wrote a '__full__' sentinel into sync_change).
        pull = sync.get_changes_since(s2, since=0, file_uuid=s2.file_uuid())
        assert pull["full"] is True
        assert [p["id"] for p in pull["tables"]["planner_profile"]] == [1]
        assert pull["tables"]["planner_context"][0]["profile_id"] == 1
        assert {r["key"] for r in pull["tables"]["planner_state"]} == {"config:1", "session:1"}
    finally:
        s2.close()


def test_sync_concurrent_offline_profile_create_deduplicates():
    """Two offline clients creating the same profile name merge cleanly instead of losing edits."""
    s = Store.memory()

    # Client A syncs first and creates "Activities"
    res_a = sync.apply_sync_ops(s, "client-a", [
        {
            "op_id": "a1",
            "type": "planner_profile.create",
            "ts": "2099-01-01T01:00:00.000001Z",
            "payload": {"temp_id": -1, "name": "Activities"},
        },
        {
            "op_id": "a2",
            "type": "planner_context.save",
            "ts": "2099-01-01T01:00:00.000002Z",
            "payload": {"temp_id": -2, "profile_id": -1, "name": "Sunny", "tags": ["outdoor"], "cost": 1.0},
        },
    ])
    assert res_a["ok"] is True
    real_pid = res_a["id_map"]["planner_profile"]["-1"]

    # Client B was offline and also created "activities" (case-insensitive) + its own context/config/session
    res_b = sync.apply_sync_ops(s, "client-b", [
        {
            "op_id": "b1",
            "type": "planner_profile.create",
            "ts": "2099-01-01T01:05:00.000001Z",
            "payload": {"temp_id": -10, "name": "activities"},
        },
        {
            "op_id": "b2",
            "type": "planner_context.save",
            "ts": "2099-01-01T01:05:00.000002Z",
            "payload": {"temp_id": -11, "profile_id": -10, "name": "Rainy", "tags": ["indoor"], "cost": 2.0},
        },
        {
            "op_id": "b3",
            "type": "planner_state.set_config",
            "ts": "2099-01-01T01:05:00.000003Z",
            "payload": {"profile_id": -10, "config": {"match_mode": "all"}},
        },
        {
            "op_id": "b4",
            "type": "planner_state.set_session",
            "ts": "2099-01-01T01:05:00.000004Z",
            "payload": {"profile_id": -10, "session": {"order": ["ctx:-11"]}},
        },
    ])
    assert res_b["ok"] is True
    assert all(r["status"] == "applied" for r in res_b["results"])
    assert res_b["id_map"]["planner_profile"]["-10"] == real_pid
    rainy_id = res_b["id_map"]["planner_context"]["-11"]
    assert {c.name for c in load_planner_contexts(s, profile_id=real_pid)} == {"Sunny", "Rainy"}
    assert load_planner_config(s, profile_id=real_pid).match_mode == "all"
    assert load_planner_session(s, profile_id=real_pid).order == (f"ctx:{rainy_id}",)


def test_sync_planner_context_save_respects_lww_and_ignores_positive_temp_id():
    """Older offline planner_context.save must not clobber newer edits, and positive IDs must not enter sync_id_map."""
    s = Store.memory()

    # Client A creates and updates "Woolworths" at 10:05
    res_a = sync.apply_sync_ops(s, "client-a", [
        {
            "op_id": "a1",
            "type": "planner_context.save",
            "ts": "2099-01-01T10:05:00.000001Z",
            "payload": {
                "temp_id": -1,
                "profile_id": 1,
                "name": "Woolworths",
                "tags": ["groceries", "bakery"],
                "cost": 2.0,
                "pinned": True,
            },
        },
    ])
    assert res_a["ok"] is True
    real_cid = res_a["id_map"]["planner_context"]["-1"]

    # Client B had an older offline save (10:00) with temp_id=-5 AND a newer session referencing ctx:-5 (10:06)
    res_b = sync.apply_sync_ops(s, "client-b", [
        {
            "op_id": "b1",
            "type": "planner_context.save",
            "ts": "2099-01-01T10:00:00.000001Z",
            "payload": {
                "temp_id": -5,
                "profile_id": 1,
                "name": "Woolworths",
                "tags": ["groceries"],
                "cost": 1.0,
                "pinned": False,
            },
        },
        {
            "op_id": "b2",
            "type": "planner_state.set_session",
            "ts": "2099-01-01T10:06:00.000001Z",
            "payload": {"profile_id": 1, "session": {"order": ["ctx:-5"]}},
        },
    ])
    assert res_b["results"][0]["status"] == "lww_skipped"
    assert res_b["results"][1]["status"] == "applied"
    assert res_b["id_map"]["planner_context"]["-5"] == real_cid
    # Server kept Client A's newer values
    ctxs = load_planner_contexts(s, profile_id=1)
    assert len(ctxs) == 1
    assert ctxs[0].tags == ("groceries", "bakery")
    assert ctxs[0].cost == 2.0
    assert ctxs[0].pinned is True
    # Client B's newer session still resolved ctx:-5 -> ctx:<real_cid>
    assert load_planner_session(s, profile_id=1).order == (f"ctx:{real_cid}",)

    # A newer upsert passing a positive server ID must update without polluting sync_id_map
    res_c = sync.apply_sync_ops(s, "client-c", [
        {
            "op_id": "c1",
            "type": "planner_context.save",
            "ts": "2099-01-01T10:10:00.000001Z",
            "payload": {
                "temp_id": real_cid,
                "profile_id": 1,
                "name": "Woolworths",
                "tags": ["groceries", "bakery", "deli"],
                "cost": 3.0,
                "pinned": False,
            },
        },
    ])
    assert res_c["results"][0]["status"] == "applied"
    assert "planner_context" not in res_c["id_map"]
    ctxs = load_planner_contexts(s, profile_id=1)
    assert ctxs[0].tags == ("groceries", "bakery", "deli")
    assert ctxs[0].cost == 3.0
    assert ctxs[0].pinned is False
    assert s.read("SELECT * FROM sync_id_map WHERE client_id = 'client-c'") == []
