"""Stateful randomized fuzz suite for the hashtag-based Context / Batch Planner.

Each seed performs a randomized sequence of live tree edits, context CRUD,
tag rule changes (aliases/implies/cycles/prefix/scope query), session transitions
(visited -> revisit -> exhausted, flexible assignments, ordered `->` step
progression & cycle unrolling, pause/mute, hide-until-edited resurrection),
undo/redo, sync temp-ID remapping, DB snapshots, and JSON export/import — checking
all planner mathematical invariants after every mutation.

Run 30,000 seeds on the dev host:
    uv run python tools/fuzz_campaign.py --seeds 30000 --jobs 12 \\
        tests/test_fuzz_planner.py frontend/src/lib/domain/planner_fuzz_parity.test.ts
"""

from __future__ import annotations

import json
import random
import sqlite3

import pytest
from conftest import fuzz_seeds
from treenode.core import ops, sync, versioning
from treenode.core.check import check
from treenode.core.planner import (
    build_groups,
    config_to_dict,
    evaluate_planner,
    load_planner_config,
    load_planner_contexts,
    load_planner_profiles,
    load_planner_session,
    normalize_place_name,
    session_to_dict,
)
from treenode.core.store import Store
from treenode.errors import TreenodeError
from treenode.io import export_text, import_text

_TEMPLATE_CONN: sqlite3.Connection | None = None


def _fresh_store() -> Store:
    global _TEMPLATE_CONN
    if _TEMPLATE_CONN is None:
        s0 = Store.memory()
        _TEMPLATE_CONN = s0.conn
    conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _TEMPLATE_CONN.backup(conn)
    conn.execute("PRAGMA foreign_keys = ON")
    return Store(conn, undo_depth=64)


_TAGS = (
    "coles", "woolworths", "woolies", "aldi", "supermarket", "groceries",
    "bunnings", "hardware", "kmart", "garage", "study", "office",
    "errand", "bank", "urgent", "ctx/a", "ctx/b", "ctx/flex",
)
_PLACES = ("Northland", "Hawker St", "Hawker St.", "hawker st", "Corner", "Café", "Desk", "Shop")


def _assert_planner_invariants(store: Store, seed: int, step: int) -> None:
    profiles = load_planner_profiles(store)
    assert len(profiles) >= 1, f"seed={seed} step={step}: no planner profiles"
    for prof in profiles:
        _assert_profile_invariants(store, prof.id, seed, step)


def _assert_profile_invariants(store: Store, profile_id: int, seed: int, step: int) -> None:
    res = evaluate_planner(store, profile_id=profile_id)
    cfg = load_planner_config(store, profile_id=profile_id)

    # 1. Each item appears once per context, or once overall when optimised.
    if cfg.display_mode == "all":
        assert not res.alternatives
    occurrences: set[tuple[str, str]] = set()
    seen_stop_keys: set[str] = set()
    for st in res.stops:
        assert st.cost > 0, f"seed={seed} step={step}: non-positive cost"
        for it in st.items:
            assert not it.done, f"seed={seed} step={step}: completed item in planned stop"
            context = (st.repeat_of or st.key) if cfg.display_mode == "all" else ""
            assert (context, it.item_key) not in occurrences, (
                f"seed={seed} step={step}: duplicate item {it.item_key} in stops"
            )
            occurrences.add((context, it.item_key))
            seen_stop_keys.add(it.item_key)

    needs_keys = {it.item_key for it in res.needs_assignment}
    unmatched_keys = {it.item_key for it in res.unmatched}
    assert seen_stop_keys.isdisjoint(needs_keys), f"seed={seed} step={step}: stop & needs overlap"
    assert seen_stop_keys.isdisjoint(unmatched_keys), f"seed={seed} step={step}: stop & unmatched overlap"
    assert needs_keys.isdisjoint(unmatched_keys), f"seed={seed} step={step}: needs & unmatched overlap"

    # 2. Paused / dismissed / completed are disjoint from active buckets
    active_nids = {
        it.node_id
        for bucket in (
            [it for st in res.stops for it in st.items],
            res.needs_assignment,
            res.unmatched,
        )
        for it in bucket
    }
    paused_nids = {it.node_id for it in res.paused}
    dismissed_nids = {it.node_id for it in res.dismissed}
    completed_nids = {it.node_id for it in res.completed}
    assert active_nids.isdisjoint(paused_nids), f"seed={seed} step={step}: active & paused overlap"
    assert active_nids.isdisjoint(dismissed_nids), f"seed={seed} step={step}: active & dismissed overlap"
    assert active_nids.isdisjoint(completed_nids), f"seed={seed} step={step}: active & completed overlap"

    # 3. Ordered step (`->`) chain monotonicity: stop_idx(leg k-1) <= stop_idx(leg k)
    leg_positions: dict[int, list[tuple[int, int]]] = {}
    for stop_idx, st in enumerate(res.stops):
        for it in st.items:
            if it.leg is not None:
                leg_positions.setdefault(it.leg.source_id, []).append((it.leg.index, stop_idx))
    for nid, pairs in leg_positions.items():
        pairs.sort(key=lambda x: x[0])
        for i in range(1, len(pairs)):
            assert pairs[i][1] >= pairs[i - 1][1], (
                f"seed={seed} step={step}: out-of-order legs for node {nid}: {pairs}"
            )
        # Exactly one active leg per chain if the minimal remaining leg is planned
        active_legs = {
            it.item_key for st in res.stops for it in st.items
            if it.leg is not None and it.leg.source_id == nid and it.leg.active
        }
        assert len(active_legs) <= 1, f"seed={seed} step={step}: multiple active legs for {nid}"

    # 4. Coverage bounds
    assert 0 <= res.covered_count <= res.total_active, f"seed={seed} step={step}: bad coverage"
    if not res.unmatched and not res.needs_assignment:
        assert res.covered_count == res.total_active, (
            f"seed={seed} step={step}: uncovered items missing from unmatched/needs_assignment"
        )

    # 5. Grouping preserves every item in every stop without loss or duplication
    parent_names = {r["id"]: r["name"] for r in store.read("SELECT id, name FROM node WHERE deleted_at IS NULL")}
    for st in res.stops:
        groups = build_groups(st.items, parent_names, group_inherited=cfg.group_inherited)
        flat = [it.item_key for g in groups for it in g.items]
        expected = [it.item_key for it in st.items]
        assert len(flat) == len(expected) and set(flat) == set(expected), (
            f"seed={seed} step={step}: build_groups mismatch"
        )

    # 6. Place-name normalization idempotence
    for st in res.stops:
        n1 = normalize_place_name(st.name)
        assert normalize_place_name(n1) == n1


@pytest.mark.parametrize("seed", fuzz_seeds(range(40)))
def test_fuzz_planner_state_machine(seed: int) -> None:
    rnd = random.Random(seed)
    s = _fresh_store()
    try:
        task_tid = ops.create_type(s, "Task")
        cb_def = ops.add_field_def(s, "type", task_tid, "done", "checkbox")

        use_prefix = rnd.random() < 0.15
        tag_pool = ("ctx/a", "ctx/b", "ctx/flex", "urgent", "other") if use_prefix else _TAGS[:15]

        # Seed initial contexts & config
        for i in range(rnd.randint(1, 4)):
            cname = f"{rnd.choice(_PLACES)}_{i}"
            ctags = rnd.sample(tag_pool, rnd.randint(1, min(3, len(tag_pool))))
            cost = rnd.choice([0.5, 1.0, 1.0, 2.0, 4.0])
            ops.save_planner_context(s, cname, ctags, cost, pinned=rnd.random() < 0.25)

        ops.set_planner_config(s, {
            "scope_query": rnd.choice(["", "", "completed=false", "has:tags"]),
            "tag_prefix": "ctx/" if use_prefix else "",
            "match_mode": rnd.choice(["any", "any", "all"]),
            "display_mode": "all" if seed % 2 else "optimised",
            "inherit_tags": rnd.random() < 0.85,
            "group_inherited": rnd.random() < 0.8,
            "aliases": {"woolies": "woolworths"} if (not use_prefix and rnd.random() < 0.6) else {},
            "implies": (
                {"coles": ["supermarket"], "woolworths": ["supermarket"], "supermarket": ["groceries"]}
                if (not use_prefix and rnd.random() < 0.6)
                else ({"ctx/a": ["ctx/b"]} if use_prefix else {})
            ),
            "flexible_tags": ["ctx/flex"] if use_prefix else (["errand"] if rnd.random() < 0.6 else []),
            "muted_tags": [rnd.choice(tag_pool)] if rnd.random() < 0.2 else [],
        })

        def _rand_name(step: int) -> str:
            if rnd.random() < 0.25:
                arrow = rnd.choice([" -> ", " → "])
                legs = rnd.randint(2, 3)
                return f"Move{step} " + arrow.join(f"#{rnd.choice(tag_pool)}" for _ in range(legs))
            k = rnd.choice([0, 1, 1, 2])
            ts = " ".join(f"#{rnd.choice(tag_pool)}" for _ in range(k))
            return f"Node{step}" + (f" {ts}" if ts else "")

        # Seed 3..7 initial nodes
        for i in range(rnd.randint(3, 7)):
            live = list(s.index.walk())
            pid = rnd.choice([None, *live]) if live else None
            tid = task_tid if rnd.random() < 0.6 else 1
            nid = ops.create_node(s, _rand_name(i), pid, type_id=tid)
            if tid == task_tid and rnd.random() < 0.2:
                ops.set_field_value(s, nid, cb_def, "true")

        _assert_planner_invariants(s, seed, 0)

        # Random walk of 18 stateful mutations across active profile(s)
        active_pid = 1
        for step in range(1, 19):
            profs = load_planner_profiles(s)
            if not any(p.id == active_pid for p in profs):
                active_pid = profs[0].id
            live = list(s.index.walk())
            ctxs = load_planner_contexts(s, profile_id=active_pid)
            res = evaluate_planner(s, profile_id=active_pid)
            sess = session_to_dict(load_planner_session(s, profile_id=active_pid))
            cfg = config_to_dict(load_planner_config(s, profile_id=active_pid))

            action = rnd.choice([
                "create_node", "rename_node", "move_node", "toggle_cb", "trash_node",
                "add_ctx", "edit_ctx", "pin_ctx", "del_ctx", "shift_ctx",
                "mark_visited", "assign_flex", "advance_leg", "undo_leg",
                "pause_node", "dismiss_node", "reorder_stops", "new_session",
                "edit_config", "undo_redo", "sync_temp_push",
                "create_profile", "switch_profile", "rename_profile", "delete_profile",
            ])

            try:
                if action == "create_node":
                    pid = rnd.choice([None, *live]) if live else None
                    tid = task_tid if rnd.random() < 0.6 else 1
                    ops.create_node(s, _rand_name(step + 100), pid, type_id=tid)
                elif action == "rename_node" and live:
                    nid = rnd.choice(live)
                    ops.rename_node(s, nid, _rand_name(step + 200))
                elif action == "move_node" and len(live) >= 2:
                    nid = rnd.choice(live)
                    anc_excl = {nid} | set(s.index.descendants(nid))
                    targets = [None] + [x for x in live if x not in anc_excl]
                    ops.move_nodes(s, [nid], rnd.choice(targets))
                elif action == "toggle_cb" and live:
                    nid = rnd.choice(live)
                    cbs = ops.checkbox_states(s, nid)
                    if cbs:
                        ops.toggle_checkbox(s, [nid], cbs[-1][0].name, def_id=cbs[-1][0].id)
                elif action == "trash_node" and len(live) > 1:
                    ops.trash_nodes(s, [rnd.choice(live)])
                elif action == "add_ctx":
                    cname = f"{rnd.choice(_PLACES)}_{step}"
                    ops.save_planner_context(
                        s, cname, rnd.sample(tag_pool, rnd.randint(1, 2)),
                        rnd.choice([0.5, 1.0, 2.5]), pinned=rnd.random() < 0.3,
                        profile_id=active_pid,
                    )
                elif action == "edit_ctx" and ctxs:
                    c = rnd.choice(ctxs)
                    ops.update_planner_context(
                        s, c.id,
                        tags=rnd.sample(tag_pool, rnd.randint(1, 2)),
                        cost=rnd.choice([0.25, 1.0, 3.0]),
                    )
                elif action == "pin_ctx" and ctxs:
                    c = rnd.choice(ctxs)
                    ops.set_planner_context_pinned(s, c.id, not c.pinned)
                elif action == "del_ctx" and len(ctxs) > 1:
                    ops.delete_planner_context(s, rnd.choice(ctxs).id)
                elif action == "shift_ctx" and len(ctxs) >= 2:
                    ops.shift_planner_context(s, rnd.choice(ctxs).id, rnd.choice([-1, 1]))
                elif action == "mark_visited" and res.stops:
                    st = rnd.choice(res.stops)
                    bkey = st.repeat_of or st.key
                    active_keys = [it.item_key for it in st.items if it.leg is None or it.leg.active]
                    prev = sess["visits"].get(bkey, {"item_ids": [], "exhausted_ids": []})
                    iids = list(dict.fromkeys(prev["item_ids"] + active_keys))
                    eids = list(dict.fromkeys(prev["exhausted_ids"] + (active_keys if st.return_visit else [])))
                    sess["visits"][bkey] = {"item_ids": iids, "exhausted_ids": eids}
                    ops.set_planner_session(s, sess, profile_id=active_pid)
                elif action == "assign_flex" and res.needs_assignment:
                    it = rnd.choice(res.needs_assignment)
                    sess["assignments"][it.item_key] = rnd.choice(_PLACES)
                    ops.set_planner_session(s, sess, profile_id=active_pid)
                elif action == "advance_leg":
                    active_legs = [
                        it for st in res.stops for it in st.items
                        if it.leg is not None and it.leg.active
                    ]
                    if active_legs:
                        it = rnd.choice(active_legs)
                        if it.leg.index + 1 < it.leg.count:
                            sess["legs_done"][str(it.leg.source_id)] = it.leg.index + 1
                            ops.set_planner_session(s, sess, profile_id=active_pid)
                elif action == "undo_leg" and sess["legs_done"]:
                    k = rnd.choice(list(sess["legs_done"].keys()))
                    if sess["legs_done"][k] <= 1:
                        del sess["legs_done"][k]
                    else:
                        sess["legs_done"][k] -= 1
                    ops.set_planner_session(s, sess, profile_id=active_pid)
                elif action == "pause_node" and live:
                    nid = rnd.choice(live)
                    if nid in sess["paused_nodes"]:
                        sess["paused_nodes"] = [x for x in sess["paused_nodes"] if x != nid]
                    else:
                        sess["paused_nodes"].append(nid)
                    ops.set_planner_session(s, sess, profile_id=active_pid)
                elif action == "dismiss_node":
                    all_act = [it for st in res.stops for it in st.items]
                    if all_act:
                        it = rnd.choice(all_act)
                        sess["dismissed"][str(it.node_id)] = it.fingerprint
                        ops.set_planner_session(s, sess, profile_id=active_pid)
                elif action == "reorder_stops" and len(res.stops) >= 2:
                    keys = [st.key for st in res.stops]
                    rnd.shuffle(keys)
                    sess["order"] = keys
                    ops.set_planner_session(s, sess, profile_id=active_pid)
                elif action == "new_session":
                    ops.set_planner_session(s, {
                        "paused_nodes": sess["paused_nodes"],
                        "dismissed": sess["dismissed"],
                    }, profile_id=active_pid)
                elif action == "edit_config":
                    cfg["match_mode"] = rnd.choice(["any", "all"])
                    cfg["display_mode"] = rnd.choice(["all", "optimised"])
                    cfg["inherit_tags"] = rnd.random() < 0.8
                    cfg["group_inherited"] = rnd.random() < 0.8
                    cfg["scope_query"] = rnd.choice(["", "completed=false", "has:tags", "is:root"])
                    if rnd.random() < 0.3:
                        cfg["muted_tags"] = [rnd.choice(tag_pool)] if rnd.random() < 0.5 else []
                    ops.set_planner_config(s, cfg, profile_id=active_pid)
                elif action == "create_profile":
                    if len(profs) < 4:
                        active_pid = ops.create_planner_profile(s, f"Prof_{step}")
                elif action == "switch_profile":
                    active_pid = rnd.choice(profs).id
                elif action == "rename_profile":
                    ops.rename_planner_profile(s, active_pid, f"Renamed_{step}")
                elif action == "delete_profile":
                    if len(profs) > 1:
                        ops.delete_planner_profile(s, active_pid)
                        active_pid = load_planner_profiles(s)[0].id
                elif action == "undo_redo":
                    before_all = {p.id: evaluate_planner(s, profile_id=p.id) for p in profs}
                    if s.undo() is not None:
                        _assert_planner_invariants(s, seed, step)
                        assert s.redo() is not None
                        after_all = {p.id: evaluate_planner(s, profile_id=p.id) for p in load_planner_profiles(s)}
                        assert after_all == before_all, f"seed={seed} step={step}: redo changed planner output"
                elif action == "sync_temp_push":
                    t_pid = -(step * 10 + 3) if rnd.random() < 0.4 else active_pid
                    t_cid = -(step * 10 + 1)
                    t_nid = -(step * 10 + 2)
                    t_tag = rnd.choice(tag_pool)
                    batch = []
                    if t_pid < 0:
                        batch.append({
                            "op_id": f"p_{step}",
                            "type": "planner_profile.create",
                            "ts": f"2099-01-01T01:{step:02d}:00.000000Z",
                            "payload": {"temp_id": t_pid, "name": f"SyncProf_{step}"},
                        })
                    batch.extend([
                        {
                            "op_id": f"c_{step}",
                            "type": "planner_context.save",
                            "ts": f"2099-01-01T01:{step:02d}:00.000001Z",
                            "payload": {"temp_id": t_cid, "profile_id": t_pid, "name": f"SyncCtx_{step}", "tags": [t_tag], "cost": 1.0},
                        },
                        {
                            "op_id": f"n_{step}",
                            "type": "node.create",
                            "ts": f"2099-01-01T01:{step:02d}:00.000002Z",
                            "payload": {"temp_id": t_nid, "name": f"SyncTask_{step} #{t_tag}", "parent_id": None, "type_id": 1},
                        },
                        {
                            "op_id": f"s_{step}",
                            "type": "planner_state.set_session",
                            "ts": f"2099-01-01T01:{step:02d}:00.000003Z",
                            "payload": {"profile_id": t_pid, "session": {"order": [f"ctx:{t_cid}"], "paused_nodes": [t_nid]}},
                        },
                    ])
                    r = sync.apply_sync_ops(s, f"fuzz_{seed}", batch)
                    assert r["ok"] is True
            except TreenodeError:
                pass

            _assert_planner_invariants(s, seed, step)

        # End-of-seed checks: DB integrity, DB snapshot restore, JSON export/import round-trip
        issues = [x for x in check(s) if x.kind not in ("missing_required", "broken_wikilink")]
        assert not issues, f"seed={seed}: integrity issues {issues}"

        if seed % 5 == 0:
            before_eval = {p.id: evaluate_planner(s, profile_id=p.id) for p in load_planner_profiles(s)}
            snap_id = versioning.create_db_snapshot(s, f"s{seed}")
            ops.set_planner_config(s, {"scope_query": "#nonexistent_tag_xyz"}, profile_id=load_planner_profiles(s)[0].id)
            versioning.restore_db_snapshot(s, snap_id, auto_snapshot=False)
            after_eval = {p.id: evaluate_planner(s, profile_id=p.id) for p in load_planner_profiles(s)}
            assert after_eval == before_eval, f"seed={seed}: snapshot restore diverged"

            exported = export_text(s, "json")
            s2 = _fresh_store()
            try:
                import_text(s2, "json", exported)
                d1 = json.loads(exported)
                d2 = json.loads(export_text(s2, "json"))
                assert d2.get("planner_profiles") == d1.get("planner_profiles")
                assert d2.get("planner_contexts") == d1.get("planner_contexts")
                assert d2.get("planner_config") == d1.get("planner_config")
            finally:
                s2.close()
    finally:
        s.close()
