"""10,000-seed fuzz suite for node cloning, node snapshots, whole-DB snapshots,
per-node branches (including nested branches), structured diffs, undo/redo,
and multi-client sync.

Each test uses `fuzz_seeds(...)` so `tools/fuzz_campaign.py --seeds 10000`
shards it across cores and any failure reproduces deterministically via
`TREENODE_FUZZ_SEEDS=<seed>-<seed> uv run pytest tests/test_fuzz_clone_snapshots.py`.
"""

from __future__ import annotations

import copy
import json
import random
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import fuzz_seeds

from treenode.core import fields as F
from treenode.core import ops
from treenode.core import remote_sync as RS
from treenode.core import sync as S
from treenode.core import typesys as T
from treenode.core import versioning as V
from treenode.core.check import check
from treenode.core.fields import Kind
from treenode.core.index import NodeIndex
from treenode.core.rollup import rollups
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from treenode.db.schema import ROOT_TYPE_ID
from treenode.errors import TreenodeError

_TEMPLATE_CONN: sqlite3.Connection | None = None


def _fresh_memory_store(undo_depth: int = 500) -> Store:
    """Fast isolated `:memory:` Store cloned from a pristine schema template."""
    global _TEMPLATE_CONN
    if _TEMPLATE_CONN is None:
        s0 = Store.open(":memory:", undo_depth=undo_depth)
        _TEMPLATE_CONN = s0.conn
    conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _TEMPLATE_CONN.backup(conn)
    conn.execute("PRAGMA foreign_keys = ON")
    return Store(conn, undo_depth=undo_depth)

_ALL_DATA_TABLES = (
    "type",
    "type_default_tag",
    "node",
    "field_def",
    "field_value",
    "node_tag",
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

_DB_SNAPSHOT_TABLES = (
    "type",
    "type_default_tag",
    "node",
    "field_def",
    "field_value",
    "node_tag",
    "bookmark",
    "saved_search",
    "voice_readout",
    "planner_profile",
    "planner_context",
    "planner_state",
    "node_branch",
    "node_snapshot",
)

_TAGS = ["alpha", "beta", "proj/sub", "urgent", "work", "straße", "日本"]
_SPECIAL_NAMES = [
    "Item",
    "a/b",
    "Slash/Child/Leaf",
    "Straße #tag",
    "Café",
    "日本語",
    "q\"uote",
    "it's",
    "Node (1)",
    "[ ] Todo",
]


def _dump_tables(store: Store, tables: tuple[str, ...] = _ALL_DATA_TABLES) -> dict[str, list[tuple[Any, ...]]]:
    out: dict[str, list[tuple[Any, ...]]] = {}
    for tbl in tables:
        rows = [tuple(r) for r in store.conn.execute(f'SELECT * FROM "{tbl}"').fetchall()]
        rows.sort(key=lambda t: tuple("" if x is None else f"{type(x).__name__}:{x}" for x in t))
        out[tbl] = rows
    return out


def _assert_invariants(store: Store, ctx: str, *, allow_missing_required: bool = False, full: bool = True) -> None:
    assert store.conn.execute("PRAGMA foreign_key_check").fetchall() == [], (
        f"FK violation after {ctx}"
    )

    if full:
        allowed = {"broken_wikilink"}
        if allow_missing_required:
            allowed.add("missing_required")
        issues = [i for i in check(store) if i.kind not in allowed]
        assert not issues, f"Integrity issues after {ctx}: {issues}"

        # Verify every node_link field_value has consistent value_text & value_num
        for r in store.read(
            "SELECT fv.node_id, fv.field_def_id, fv.value_text, fv.value_num "
            "FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
            "WHERE fd.kind = 'node_link'"
        ):
            target_id = int(r["value_text"])
            assert r["value_num"] == float(target_id), (
                f"node_link value_num drift after {ctx}: row={r}"
            )

        # Verify live nodes never contain newlines in their name
        for r in store.read("SELECT id, name FROM node"):
            assert "\n" not in r["name"] and "\r" not in r["name"], (
                f"multiline node name after {ctx}: id={r['id']} name={r['name']!r}"
            )

    # Verify NodeIndex matches fresh rebuild from SQLite
    fresh = NodeIndex(store.conn)
    assert set(store.index.entries) == set(fresh.entries), f"Index entry set mismatch after {ctx}"
    for nid, e in fresh.entries.items():
        cur = store.index.entries[nid]
        assert (
            cur.parent_id == e.parent_id
            and cur.position == e.position
            and cur.name == e.name
            and cur.type_id == e.type_id
            and cur.deleted_at == e.deleted_at
            and cur.branch_id == e.branch_id
        ), f"Index drift on node {nid} after {ctx}: live={cur} fresh={e}"
    assert list(store.index.walk()) == list(fresh.walk()), f"Index walk mismatch after {ctx}"

    if full:
        # Verify active branch uniqueness per owner node
        by_owner: dict[int, list[dict[str, Any]]] = {}
        for br in store.read("SELECT * FROM node_branch"):
            by_owner.setdefault(br["node_id"], []).append(br)
        for owner_id, brs in by_owner.items():
            active_cnt = sum(1 for b in brs if b["is_active"])
            assert active_cnt == 1, f"Owner {owner_id} has {active_cnt} active branches after {ctx}: {brs}"


def _assert_undo_redo_roundtrip(store: Store, steps: int, ctx: str, *, include_db_snap: bool = True) -> None:
    """Undo up to `steps` actions, verify invariants after undo, then redo and verify exact state."""
    tables = _ALL_DATA_TABLES if include_db_snap else _DB_SNAPSHOT_TABLES
    before = _dump_tables(store, tables)
    undone = 0
    for _ in range(steps):
        lbl = store.undo()
        if lbl is None:
            break
        undone += 1
    if undone:
        _assert_invariants(store, f"{ctx} undo#{undone}", allow_missing_required=True, full=True)
    for k in range(undone):
        lbl = store.redo()
        assert lbl is not None, f"redo failed at {k}/{undone} after {ctx}"
    if undone:
        _assert_invariants(store, f"{ctx} redo#{undone}", allow_missing_required=True, full=True)
    after = _dump_tables(store, tables)
    assert after == before, f"Undo/redo roundtrip mismatch after {ctx}"


def _sample_sheet(rng: random.Random, tag: int) -> Sheet:
    if rng.random() < 0.2:
        return Sheet.empty()
    s = Sheet.empty()
    s = s.set_cell(0, 0, f"Item{tag}")
    s = s.set_cell(0, 1, str(rng.randint(1, 50)))
    s = s.set_cell(1, 1, "=B1*2")
    return s


def _set_random_field(store: Store, rng: random.Random, nid: int, d: F.FieldDef, live: list[int]) -> None:
    k = d.kind
    if k is Kind.STRING:
        val: Any = rng.choice(["hello", f"val #{rng.choice(_TAGS)}", "a/b", "straße", ""])
        if val == "":
            val = "x"
    elif k is Kind.TEXT:
        val = f"line1 #{rng.choice(_TAGS)}\nline2"
    elif k is Kind.INTEGER:
        lo = int(d.min_value) if d.min_value is not None else -50
        hi = int(d.max_value) if d.max_value is not None else 100
        val = rng.randint(lo, max(lo, hi))
    elif k is Kind.FLOAT:
        val = round(rng.uniform(-25.0, 75.0), 2)
    elif k is Kind.CURRENCY:
        val = f"AUD {rng.randint(1, 200)}.50"
    elif k is Kind.BOOLEAN:
        val = rng.choice([True, False])
    elif k is Kind.CHECKBOX:
        val = rng.choice([True, False, F.CANCELLED] if d.allow_cancelled else [True, False])
    elif k is Kind.DATE:
        val = f"2026-0{rng.randint(1, 9)}-{rng.randint(10, 28)}"
    elif k is Kind.DATETIME:
        val = f"2026-0{rng.randint(1, 9)}-{rng.randint(10, 28)}T12:00:00Z"
    elif k is Kind.ENUM:
        val = rng.choice(d.enum_values) if d.enum_values else "low"
    elif k is Kind.URL:
        val = "https://example.com/a/b"
    elif k is Kind.NODE_LINK:
        if not live:
            return
        val = rng.choice(live)
    elif k is Kind.SPREADSHEET:
        ops.update_sheet(store, nid, d.id, _sample_sheet(rng, rng.randint(1, 99)))
        return
    else:
        return
    ops.set_field_value(store, nid, d.id, val)


def _seed_rich_store(rng: random.Random) -> tuple[Store, dict[str, Any]]:
    """Create a rich in-memory Store with 3-level type hierarchy, chained field overrides,
    all field kinds, tags, spreadsheets, node_links, bookmarks, saved searches, voice readouts."""
    store = _fresh_memory_store(undo_depth=500)
    # 3-level type hierarchy: Node -> Work -> Task -> SubTask (tests multi-level overrides!)
    t_work = ops.create_type(store, "Work", ROOT_TYPE_ID, icon="W", color="cyan")
    t_task = ops.create_type(store, "Task", t_work, icon="T", color="green")
    t_sub = ops.create_type(store, "SubTask", t_task, icon="S", color="yellow")
    if rng.random() < 0.7:
        ops.set_type_child_type(store, t_work, t_task)
    if rng.random() < 0.5:
        ops.set_type_child_type(store, t_task, rng.choice([t_sub, t_work]))  # includes cyclic child_type_id!
    if rng.random() < 0.25:
        ops.set_type_child_type(store, t_sub, t_sub)  # self-cycle!
    ops.set_type_default_tags(store, t_work, ["work"])

    # Type fields including chained override: Work.Cost -> Task overrides -> SubTask overrides
    f_cost = ops.add_field_def(store, "type", t_work, "Cost", Kind.INTEGER, min_value="0", rollup="sum")
    if rng.random() < 0.8:
        ops.set_field_override(store, t_task, f_cost, min_value="1", max_value="500")
    if rng.random() < 0.6:
        ops.set_field_override(store, t_sub, f_cost, min_value="2", max_value="250")
    f_done = ops.add_field_def(store, "type", t_task, "completed", Kind.CHECKBOX, allow_cancelled=True)
    f_ref = ops.add_field_def(store, "type", t_work, "Ref", Kind.NODE_LINK)
    f_prio = ops.add_field_def(store, "type", t_task, "Priority", Kind.ENUM, enum_values=["low", "med", "high"])
    f_sheet = ops.add_field_def(store, "type", t_work, "Calc", Kind.SPREADSHEET)
    f_note = ops.add_field_def(store, "type", t_work, "Summary", Kind.STRING)

    # Initial tree of 6..12 nodes
    type_pool = [ROOT_TYPE_ID, t_work, t_task, t_sub]
    nodes: list[int] = []
    n_init = rng.randint(6, 12)
    for i in range(n_init):
        parent = None if i < 2 else rng.choice([None, *nodes])
        tid = rng.choice(type_pool)
        base = rng.choice(_SPECIAL_NAMES)
        tag_sfx = f" #{rng.choice(_TAGS)}" if rng.random() < 0.4 else ""
        notes = f"note {i} #{rng.choice(_TAGS)}" if rng.random() < 0.5 else ""
        nid = ops.create_node(store, f"{base}_{i}{tag_sfx}", parent, type_id=tid, notes=notes)
        nodes.append(nid)
        if rng.random() < 0.4:
            ops.add_manual_tags(store, [nid], [rng.choice(_TAGS)])
        if rng.random() < 0.45:
            kind = rng.choice([
                Kind.STRING, Kind.TEXT, Kind.INTEGER, Kind.FLOAT, Kind.CURRENCY,
                Kind.BOOLEAN, Kind.CHECKBOX, Kind.DATE, Kind.DATETIME, Kind.ENUM,
                Kind.URL, Kind.NODE_LINK, Kind.SPREADSHEET,
            ])
            opts: dict[str, Any] = {}
            if kind is Kind.CHECKBOX:
                opts["allow_cancelled"] = True
            elif kind is Kind.ENUM:
                opts["enum_values"] = ["low", "med", "high"]
            adid = ops.add_field_def(store, "node", nid, f"Adhoc_{i}", kind, **opts)
            if rng.random() < 0.7:
                try:
                    _set_random_field(store, rng, nid, ops._get_def(store, adid), nodes)
                except TreenodeError:
                    pass

    # Populate type fields (including internal & cross-branch node_links + spreadsheets)
    for nid in nodes:
        for d in ops.node_fields(store, nid):
            if not d.is_adhoc and rng.random() < 0.45:
                try:
                    _set_random_field(store, rng, nid, d, nodes)
                except TreenodeError:
                    pass

    # Add a bookmark, saved search, voice readout
    if nodes and rng.random() < 0.7:
        ops.set_bookmark(store, rng.choice(nodes), letter="a", name="bmA")
    if rng.random() < 0.5:
        ops.save_search(store, "s1", "#work")
    if rng.random() < 0.5:
        ops.save_voice_readout(store, "v1", "#work", max_words=10)

    meta = {
        "types": [t_work, t_task, t_sub],
        "fields": [f_cost, f_done, f_ref, f_prio, f_sheet, f_note],
    }
    return store, meta


def _subtree_signature(store: Store, root_id: int) -> dict[str, Any]:
    """Canonical content signature of a live subtree (ignoring node IDs/timestamps) for clone fidelity checks."""
    row = store.get("node", root_id)
    assert row is not None
    tags = sorted(
        (r["tag"], r["source"])
        for r in store.read("SELECT tag, source FROM node_tag WHERE node_id = ?", (root_id,))
    )
    adhoc_defs = [
        (d.name, d.kind.value, d.position, d.required, d.default_value, d.min_value, d.max_value,
         d.regex, tuple(d.enum_values or ()), d.rollup, d.allow_cancelled)
        for d in T.own_field_defs(store, "node", root_id)
    ]
    vals = sorted(
        (r["name"], r["kind"], r["owner_kind"], r["value_text"], r["value_num"], r["currency_code"])
        for r in store.read(
            "SELECT fd.name, fd.kind, fd.owner_kind, fv.value_text, fv.value_num, fv.currency_code "
            "FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
            "WHERE fv.node_id = ?",
            (root_id,),
        )
    )
    kids = [_subtree_signature(store, c) for c in store.index.children(root_id)]
    return {
        "name": row["name"],
        "notes": row["notes"],
        "type_id": row["type_id"],
        "expanded": row["expanded"],
        "tags": tags,
        "adhoc_defs": adhoc_defs,
        "vals": vals,
        "kids": kids,
    }


# =============================================================================
# 1. Cloning fuzzer (clone_nodes, fill_series carry, branch stash clone, fork)
# =============================================================================

@pytest.mark.parametrize("seed", fuzz_seeds(range(30)))
def test_fuzz_cloning(seed: int) -> None:
    rng = random.Random(seed ^ 0xC10E5EED)
    store, _ = _seed_rich_store(rng)
    counter = 0

    def tag() -> str:
        nonlocal counter
        counter += 1
        return f"c{counter}"

    try:
        _assert_invariants(store, f"seed={seed} init")
        steps = 24
        for step in range(steps):
            live = list(store.index.walk())
            if not live:
                ops.create_node(store, f"Revived_{tag()}")
                live = list(store.index.walk())

            op = rng.choices(
                population=[
                    "clone_deep",
                    "clone_shallow",
                    "clone_into_self_subtree",
                    "clone_multi_overlap",
                    "clone_edge_pos",
                    "fill_series_carry",
                    "branch_clone_nested",
                    "switch_branch",
                    "fork_branch",
                    "mutate_and_verify_isolation",
                    "trash_or_purge",
                    "undo_redo",
                ],
                weights=[14, 8, 10, 10, 8, 8, 10, 8, 8, 6, 4, 6],
                k=1,
            )[0]
            ctx = f"seed={seed} step={step} op={op}"

            try:
                if op == "clone_deep":
                    src = rng.choice(live)
                    # Snapshot expected content BEFORE cloning (in case parent is inside src)
                    expected = _subtree_signature(store, src)
                    dst = rng.choice([None, *live])
                    pos = rng.choice([None, 0, 1])
                    new_ids = ops.clone_nodes(store, [src], dst, pos, deep=True)
                    assert len(new_ids) == 1
                    cloned_sig = _subtree_signature(store, new_ids[0])
                    assert cloned_sig == expected, f"Deep clone fidelity mismatch at {ctx}"

                elif op == "clone_shallow":
                    src = rng.choice(live)
                    expected = _subtree_signature(store, src)
                    expected["kids"] = []
                    dst = rng.choice([None, *live])
                    new_ids = ops.clone_nodes(store, [src], dst, deep=False)
                    assert len(new_ids) == 1
                    assert _subtree_signature(store, new_ids[0]) == expected, (
                        f"Shallow clone fidelity mismatch at {ctx}"
                    )

                elif op == "clone_into_self_subtree":
                    # Specifically target cloning a node into itself or one of its own descendants!
                    with_kids = [n for n in live if store.index.children(n)]
                    src = rng.choice(with_kids) if with_kids else rng.choice(live)
                    desc = [src, *store.index.descendants(src)]
                    dst = rng.choice(desc)
                    expected = _subtree_signature(store, src)
                    new_ids = ops.clone_nodes(store, [src], dst, rng.choice([None, 0]), deep=True)
                    assert len(new_ids) == 1
                    assert _subtree_signature(store, new_ids[0]) == expected, (
                        f"Self-subtree clone mismatch at {ctx}"
                    )

                elif op == "clone_multi_overlap":
                    # Pick multiple nodes including duplicates and ancestor+descendant overlap
                    k = rng.randint(1, min(4, len(live)))
                    picks = [rng.choice(live) for _ in range(k)]
                    if picks and store.index.children(picks[0]):
                        picks.append(rng.choice(store.index.children(picks[0])))
                    if picks:
                        picks.append(picks[0])  # duplicate!
                    roots = store.index.topmost(picks)
                    deep = rng.choice([True, False])
                    expected_list = []
                    for r in roots:
                        sig = _subtree_signature(store, r)
                        if not deep:
                            sig["kids"] = []
                        expected_list.append(sig)
                    dst = rng.choice([None, *live])
                    pos = rng.choice([None, 0, 2])
                    new_ids = ops.clone_nodes(store, picks, dst, pos, deep=deep)
                    assert len(new_ids) == len(roots)
                    for nid, exp in zip(new_ids, expected_list):
                        assert _subtree_signature(store, nid) == exp

                elif op == "clone_edge_pos":
                    # Multi-root clone with negative / boundary positions MUST preserve root order!
                    k = rng.randint(1, min(3, len(live)))
                    picks = rng.sample(live, k)
                    roots = store.index.topmost(picks)
                    dst = rng.choice([None, *live])
                    pos = rng.choice([-5, -1, 0, 1, 999])
                    new_ids = ops.clone_nodes(store, picks, dst, pos, deep=rng.choice([True, False]))
                    assert len(new_ids) == len(roots)
                    if len(new_ids) >= 2:
                        positions = [store.get("node", nid)["position"] for nid in new_ids]
                        assert positions == sorted(positions), (
                            f"Multi-root clone reversed order at {ctx}: pos={pos} positions={positions}"
                        )

                elif op == "fill_series_carry":
                    # Give a node a series-friendly name and carry uncompleted children
                    target = rng.choice(live)
                    ops.rename_node(store, target, f"Day {step + 1}")
                    ops.fill_series(store, [target], carry_uncompleted=True)

                elif op == "branch_clone_nested":
                    nid = rng.choice(live)
                    bname = rng.choice([f"br-{tag()}", f"Straße-{tag()}", f"plan/a-{tag()}"])
                    V.create_branch(store, nid, bname, switch=rng.choice([True, False]))

                elif op == "switch_branch":
                    brs = store.read("SELECT id, node_id FROM node_branch WHERE is_active = 0")
                    cands = [b for b in brs if store.index.is_live(b["node_id"])]
                    if cands:
                        b = rng.choice(cands)
                        V.switch_branch(store, b["node_id"], b["id"])

                elif op == "fork_branch":
                    brs = store.read("SELECT id, node_id FROM node_branch")
                    cands = [b for b in brs if store.index.is_live(b["node_id"])]
                    if cands:
                        b = rng.choice(cands)
                        custom = rng.choice([None, "", f"Fork_{tag()}", "Fork/Slash", "bad\nname"])
                        V.fork_branch_to_sibling(store, b["id"], name=custom)

                elif op == "mutate_and_verify_isolation":
                    src = rng.choice(live)
                    before_src = _subtree_signature(store, src)
                    cloned = ops.clone_nodes(store, [src], None, deep=True)[0]
                    # Mutate clone's name, notes, tags, adhoc field -> source must be untouched!
                    ops.rename_node(store, cloned, f"Mutated_{tag()}")
                    ops.set_notes(store, cloned, f"Changed notes {tag()}")
                    ops.add_manual_tags(store, [cloned], [f"onlyclone_{tag()}"])
                    assert _subtree_signature(store, src) == before_src, (
                        f"Mutating clone affected source at {ctx}"
                    )

                elif op == "trash_or_purge":
                    if len(live) > 3:
                        picks = rng.sample(live, rng.randint(1, min(3, len(live) - 2)))
                        ops.trash_nodes(store, picks)
                        r = rng.random()
                        if r < 0.4:
                            ops.empty_trash(store)
                        elif r < 0.7:
                            tr = [x["id"] for x in ops.trash_items(store)][:3]
                            if tr:
                                cur_live = list(store.index.walk())
                                dst = rng.choice([None, *cur_live]) if cur_live else None
                                pos = rng.choice([-3, -1, 0, None])
                                restored = ops.restore_nodes_to(store, tr, dst, pos)
                                if len(restored) >= 2:
                                    positions = [store.get("node", nid)["position"] for nid in restored]
                                    assert positions == sorted(positions), (
                                        f"restore_nodes_to reversed order at {ctx}: pos={pos} positions={positions}"
                                    )

                elif op == "undo_redo":
                    _assert_undo_redo_roundtrip(store, rng.randint(1, 5), ctx)

            except TreenodeError:
                pass

            # Keep tree bounded so 10k seeds stay snappy
            if len(store.index.entries) > 120:
                cur_live = list(store.index.walk())
                if len(cur_live) > 6:
                    roots = [n for n in cur_live if store.index.get(n).parent_id is None]
                    if len(roots) > 2:
                        ops.trash_nodes(store, roots[2:])
                        ops.empty_trash(store)

            _assert_invariants(store, ctx, full=(step % 4 == 3 or step == steps - 1))

        _assert_undo_redo_roundtrip(store, rng.randint(2, 8), f"seed={seed} final")
        assert [tuple(r) for r in store.conn.execute("PRAGMA integrity_check").fetchall()] == [("ok",)]
    finally:
        store.close()


# =============================================================================
# 2. Snapshots & branches fuzzer (node snapshots, DB snapshots, schema evolution)
# =============================================================================

@pytest.mark.parametrize("seed", fuzz_seeds(range(30)))
def test_fuzz_snapshots(seed: int) -> None:
    rng = random.Random(seed ^ 0x5A95407)
    store, _ = _seed_rich_store(rng)
    counter = 0

    # Track DB snapshot payloads to assert exact full-DB restore fidelity
    db_snap_expected: dict[int, dict[str, list[tuple[Any, ...]]]] = {}

    def next_lbl(pfx: str) -> str:
        nonlocal counter
        counter += 1
        return f"{pfx}_{counter}"

    try:
        _assert_invariants(store, f"seed={seed} init")
        steps = 30
        for step in range(steps):
            live = list(store.index.walk())
            if not live:
                ops.create_node(store, next_lbl("Node"))
                live = list(store.index.walk())

            op = rng.choices(
                population=[
                    "node_snap_create",
                    "node_snap_restore_inplace",
                    "node_snap_restore_copy",
                    "node_snap_restore_branch",
                    "node_snap_delete",
                    "node_snap_diff",
                    "db_snap_create",
                    "db_snap_restore",
                    "db_snap_delete",
                    "db_snap_diff",
                    "branch_create",
                    "branch_create_from_snap",
                    "branch_switch",
                    "branch_rename",
                    "branch_promote",
                    "branch_fork",
                    "branch_delete",
                    "branch_diff",
                    "edit_tree_and_fields",
                    "invert_parent_child",
                    "schema_mutate",
                    "clone_node",
                    "trash_restore_purge",
                    "undo_redo",
                ],
                weights=[
                    10, 9, 6, 6, 3, 6,
                    6, 7, 2, 5,
                    8, 6, 8, 3, 5, 5, 4, 5,
                    10, 6, 7, 5, 5, 7,
                ],
                k=1,
            )[0]
            ctx = f"seed={seed} step={step} op={op}"

            try:
                if op == "node_snap_create":
                    nid = rng.choice(live)
                    lbl = rng.choice(["", next_lbl("snap"), "v1/beta", "with\nnewline", "Straße"])
                    sid = V.create_node_snapshot(store, nid, lbl)
                    d = V.diff_node_snapshot(store, sid)
                    assert d.is_empty, f"Fresh node snapshot diff non-empty at {ctx}: {d}"

                elif op == "node_snap_restore_inplace":
                    snaps = store.read("SELECT id, node_id FROM node_snapshot")
                    cands = [s for s in snaps if store.index.is_live(s["node_id"])]
                    if cands:
                        s = rng.choice(cands)
                        V.restore_node_snapshot(store, s["id"], mode="inplace")
                        d = V.diff_node_snapshot(store, s["id"])
                        V.format_diff_lines(d)

                elif op == "node_snap_restore_copy":
                    snaps = store.read("SELECT id, node_id FROM node_snapshot")
                    cands = [s for s in snaps if store.index.is_live(s["node_id"])]
                    if cands:
                        s = rng.choice(cands)
                        cname = rng.choice([None, "", next_lbl("Copy"), "Copy/Slash", "bad\nname"])
                        V.restore_node_snapshot(store, s["id"], mode="copy", copy_name=cname)

                elif op == "node_snap_restore_branch":
                    snaps = store.read("SELECT id, node_id FROM node_snapshot")
                    cands = [s for s in snaps if store.index.is_live(s["node_id"])]
                    if cands:
                        s = rng.choice(cands)
                        bname = rng.choice([None, "", next_lbl("fromsnap")])
                        V.restore_node_snapshot(store, s["id"], mode="branch", branch_name=bname)

                elif op == "node_snap_delete":
                    snaps = store.read("SELECT id FROM node_snapshot")
                    if snaps:
                        V.delete_node_snapshot(store, rng.choice(snaps)["id"])

                elif op == "node_snap_diff":
                    snaps = store.read("SELECT id, node_id FROM node_snapshot")
                    if snaps:
                        s = rng.choice(snaps)
                        d = V.diff_node_snapshot(store, s["id"])
                        V.format_diff_lines(d)

                elif op == "db_snap_create":
                    lbl = rng.choice(["", next_lbl("dbsnap"), "before/change", "日本語"])
                    expected = _dump_tables(store, _DB_SNAPSHOT_TABLES)
                    sid = V.create_db_snapshot(store, lbl)
                    db_snap_expected[sid] = expected
                    dd = V.diff_db_snapshot(store, sid)
                    assert dd.is_empty, f"Fresh DB snapshot diff non-empty at {ctx}: {dd}"
                    V.format_diff_lines(dd.subtree_diff)

                elif op == "db_snap_restore":
                    snaps = V.list_db_snapshots(store)
                    if snaps:
                        s = rng.choice(snaps)
                        auto = rng.choice([True, False])
                        before_safety = _dump_tables(store, _DB_SNAPSHOT_TABLES)
                        safety_id = V.restore_db_snapshot(store, s.id, auto_snapshot=auto)
                        if auto and safety_id is not None:
                            db_snap_expected[safety_id] = before_safety
                        if s.id in db_snap_expected:
                            actual = _dump_tables(store, _DB_SNAPSHOT_TABLES)
                            assert actual == db_snap_expected[s.id], (
                                f"DB snapshot {s.id} restore did not reproduce exact tables at {ctx}"
                            )
                        dd = V.diff_db_snapshot(store, s.id)
                        assert dd.is_empty, f"Post-restore DB snapshot diff non-empty at {ctx}: {dd}"

                elif op == "db_snap_delete":
                    snaps = V.list_db_snapshots(store)
                    if snaps:
                        sid = rng.choice(snaps).id
                        V.delete_db_snapshot(store, sid)
                        db_snap_expected.pop(sid, None)

                elif op == "db_snap_diff":
                    snaps = V.list_db_snapshots(store)
                    if snaps:
                        dd = V.diff_db_snapshot(store, rng.choice(snaps).id)
                        V.format_diff_lines(dd.subtree_diff)

                elif op == "branch_create":
                    nid = rng.choice(live)
                    bname = rng.choice([next_lbl("br"), "straße", "STRASSE", "a/b"])
                    V.create_branch(store, nid, bname, switch=rng.choice([True, False]))

                elif op == "branch_create_from_snap":
                    snaps = store.read("SELECT id, node_id FROM node_snapshot")
                    cands = [s for s in snaps if store.index.is_live(s["node_id"])]
                    if cands:
                        s = rng.choice(cands)
                        V.create_branch(
                            store, s["node_id"], next_lbl("snapbr"),
                            from_snapshot_id=s["id"], switch=rng.choice([True, False]),
                        )

                elif op == "branch_switch":
                    brs = store.read("SELECT id, node_id FROM node_branch")
                    cands = [b for b in brs if store.index.is_live(b["node_id"])]
                    if cands:
                        b = rng.choice(cands)
                        V.switch_branch(store, b["node_id"], b["id"])

                elif op == "branch_rename":
                    brs = store.read("SELECT id, node_id FROM node_branch WHERE name != 'main'")
                    cands = [b for b in brs if store.index.is_live(b["node_id"])]
                    if cands:
                        b = rng.choice(cands)
                        V.rename_branch(store, b["id"], next_lbl("renbr"))

                elif op == "branch_promote":
                    brs = store.read("SELECT id, node_id FROM node_branch WHERE name != 'main'")
                    cands = [b for b in brs if store.index.is_live(b["node_id"])]
                    if cands:
                        b = rng.choice(cands)
                        V.promote_branch(store, b["id"])

                elif op == "branch_fork":
                    brs = store.read("SELECT id, node_id FROM node_branch")
                    cands = [b for b in brs if store.index.is_live(b["node_id"])]
                    if cands:
                        b = rng.choice(cands)
                        V.fork_branch_to_sibling(store, b["id"], name=rng.choice([None, next_lbl("fk")]))

                elif op == "branch_delete":
                    brs = store.read("SELECT id, node_id FROM node_branch WHERE is_active = 0 AND name != 'main'")
                    cands = [b for b in brs if store.index.is_live(b["node_id"])]
                    if cands:
                        b = rng.choice(cands)
                        V.delete_branch(store, b["id"])

                elif op == "branch_diff":
                    owners = [
                        r["node_id"] for r in store.read(
                            "SELECT node_id FROM node_branch GROUP BY node_id HAVING COUNT(*) >= 2"
                        )
                    ]
                    if owners:
                        nid = rng.choice(owners)
                        brs = V.list_branches(store, nid)
                        a, b = rng.sample(brs, 2)
                        d = V.diff_branches(store, nid, a.id, b.id)
                        V.format_diff_lines(d)

                elif op == "edit_tree_and_fields":
                    nid = rng.choice(live)
                    sub = rng.choice(["create", "rename", "notes", "tag", "field", "adhoc", "sheet", "change_type"])
                    if sub == "create":
                        tids = [t.id for t in T.all_types(store)]
                        ops.create_node(store, rng.choice(_SPECIAL_NAMES) + f"_{step}", nid, type_id=rng.choice(tids))
                    elif sub == "rename":
                        ops.rename_node(store, nid, rng.choice(_SPECIAL_NAMES) + f"_{step}")
                    elif sub == "notes":
                        ops.set_notes(store, nid, f"l1 #{rng.choice(_TAGS)}\nl2 step={step}")
                    elif sub == "tag":
                        if rng.random() < 0.6:
                            ops.add_manual_tags(store, [nid], [rng.choice(_TAGS)])
                        else:
                            ops.remove_manual_tags(store, [nid], [rng.choice(_TAGS)])
                    elif sub == "field":
                        fds = ops.node_fields(store, nid)
                        if fds:
                            d = rng.choice(fds)
                            if rng.random() < 0.75:
                                _set_random_field(store, rng, nid, d, live)
                            else:
                                ops.clear_field_value(store, nid, d.id)
                    elif sub == "adhoc":
                        kind = rng.choice([Kind.STRING, Kind.INTEGER, Kind.NODE_LINK, Kind.SPREADSHEET])
                        did = ops.add_field_def(store, "node", nid, next_lbl("af"), kind)
                        _set_random_field(store, rng, nid, ops._get_def(store, did), live)
                    elif sub == "sheet":
                        sfs = ops.spreadsheet_fields(store, nid)
                        if sfs:
                            ops.update_sheet(store, nid, rng.choice(sfs).id, _sample_sheet(rng, step))
                    elif sub == "change_type":
                        tids = [t.id for t in T.all_types(store)]
                        ops.change_node_type(store, [nid], rng.choice(tids))

                elif op == "invert_parent_child":
                    # Reparent a grandchild above its parent to stress reuse_ids in restore_node_snapshot!
                    cands = [n for n in live if store.index.children(n)]
                    if cands:
                        p = rng.choice(cands)
                        c = rng.choice(store.index.children(p))
                        grand_parent = store.index.get(p).parent_id
                        ops.move_nodes(store, [c], grand_parent)
                        ops.move_nodes(store, [p], c)

                elif op == "schema_mutate":
                    sub = rng.choice([
                        "create_type", "rename_type", "delete_type",
                        "add_type_field", "del_type_field", "conv_field",
                        "tighten_opts", "move_out_of_subtree", "notes_trailing_nl",
                    ])
                    custom = [t.id for t in T.all_types(store) if not t.builtin]
                    if sub == "create_type":
                        par = rng.choice([ROOT_TYPE_ID, *custom])
                        ops.create_type(store, next_lbl("T"), par)
                    elif sub == "rename_type" and custom:
                        ops.rename_type(store, rng.choice(custom), next_lbl("TRen"))
                    elif sub == "delete_type" and custom:
                        ops.delete_type(store, rng.choice(custom), reassign=True)
                    elif sub == "add_type_field" and custom:
                        kind = rng.choice([Kind.STRING, Kind.INTEGER, Kind.CHECKBOX, Kind.SPREADSHEET])
                        # Occasionally collide with an existing ad-hoc field name!
                        adhocs = store.read("SELECT name FROM field_def WHERE owner_kind = 'node' LIMIT 1")
                        fname = adhocs[0]["name"] if (adhocs and rng.random() < 0.4) else next_lbl("tf")
                        ops.add_field_def(store, "type", rng.choice(custom), fname, kind)
                    elif sub == "del_type_field":
                        tdefs = store.read("SELECT id FROM field_def WHERE owner_kind = 'type'")
                        if tdefs:
                            ops.delete_field_def(store, rng.choice(tdefs)["id"])
                    elif sub == "conv_field":
                        tdefs = store.read("SELECT id, kind FROM field_def WHERE owner_kind = 'type'")
                        if tdefs:
                            d = rng.choice(tdefs)
                            new_k = rng.choice([Kind.STRING, Kind.TEXT, Kind.SPREADSHEET])
                            ops.update_field_def(store, d["id"], kind=new_k)
                    elif sub == "tighten_opts":
                        # Toggle allow_cancelled or tighten min/max/enum on existing defs
                        tdefs = store.read("SELECT id, kind FROM field_def WHERE owner_kind = 'type'")
                        if tdefs:
                            d = rng.choice(tdefs)
                            if d["kind"] == "checkbox":
                                ops.update_field_def(store, d["id"], allow_cancelled=rng.choice([True, False]))
                            elif d["kind"] == "integer":
                                ops.update_field_def(store, d["id"], min_value="10", max_value="50")
                            elif d["kind"] == "enum":
                                ops.update_field_def(store, d["id"], enum_values=["low", "high"])
                    elif sub == "move_out_of_subtree":
                        # Move a child out of its parent to root so a later inplace restore must NOT steal it
                        with_par = [n for n in live if store.index.get(n).parent_id is not None]
                        if with_par:
                            ops.move_nodes(store, [rng.choice(with_par)], None)
                    elif sub == "notes_trailing_nl":
                        nid = rng.choice(live)
                        cur_notes = store.get("node", nid)["notes"]
                        ops.set_notes(store, nid, cur_notes + "\n")

                elif op == "clone_node":
                    src = rng.choice(live)
                    dst = rng.choice([None, *live])
                    ops.clone_nodes(store, [src], dst, deep=rng.choice([True, False]))

                elif op == "trash_restore_purge":
                    r = rng.random()
                    if r < 0.5 and len(live) > 2:
                        ops.trash_nodes(store, [rng.choice(live)])
                    elif r < 0.75:
                        tr = ops.trash_items(store)
                        if tr:
                            ops.restore_nodes(store, [rng.choice(tr)["id"]])
                    else:
                        tr = ops.trash_items(store)
                        if tr:
                            ops.purge_nodes(store, [rng.choice(tr)["id"]])

                elif op == "undo_redo":
                    _assert_undo_redo_roundtrip(store, rng.randint(1, 5), ctx, include_db_snap=False)

            except TreenodeError:
                pass

            # Keep DB size bounded
            if len(store.index.entries) > 130:
                cur_live = list(store.index.walk())
                roots = [n for n in cur_live if store.index.get(n).parent_id is None]
                if len(roots) > 2:
                    ops.trash_nodes(store, roots[2:])
                    ops.empty_trash(store)

            _assert_invariants(store, ctx, allow_missing_required=True, full=(step % 4 == 3 or step == steps - 1))
            # Smoke-check read paths (rollups)
            if live:
                try:
                    rollups(store, live[0])
                except TreenodeError:
                    pass

        _assert_undo_redo_roundtrip(store, rng.randint(2, 6), f"seed={seed} final", include_db_snap=False)
        assert [tuple(r) for r in store.conn.execute("PRAGMA integrity_check").fetchall()] == [("ok",)]
    finally:
        store.close()


# =============================================================================
# 3. Multi-client sync fuzzer for cloning, snapshots, and branches
# =============================================================================

def _pk_tuple(table: str, row: dict[str, Any]) -> tuple[Any, ...]:
    if table == "type_default_tag":
        return (row["type_id"], row["tag"])
    if table == "node_tag":
        return (row["node_id"], row["tag"], row["source"])
    if table == "field_value":
        return (row["node_id"], row["field_def_id"])
    return (row["id"],)


def _apply_changes(
    tables: dict[str, list[dict[str, Any]]],
    changes: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    out = {k: [dict(r) for r in v] for k, v in tables.items()}
    for ch in changes:
        tbl = ch["table"]
        if tbl not in out:
            continue
        key = _pk_tuple(tbl, ch["pk"])
        rows = out[tbl]
        idx = next((i for i, r in enumerate(rows) if _pk_tuple(tbl, r) == key), None)
        if ch["op"] == "d":
            if idx is not None:
                rows.pop(idx)
        elif ch["row"] is not None:
            if idx is not None:
                rows[idx] = dict(ch["row"])
            else:
                rows.append(dict(ch["row"]))
    return out


def _canonical_tables(tables: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    return {
        tbl: sorted((dict(r) for r in rows), key=lambda r: _pk_tuple(tbl, r))
        for tbl, rows in tables.items()
    }


@pytest.mark.parametrize("seed", fuzz_seeds(range(25)))
def test_fuzz_clone_snapshot_sync(seed: int) -> None:
    """Two clients concurrently push clone, node_snapshot, db_snapshot, and branch ops
    (with negative temp IDs, retries, out-of-order arrivals) and pull deltas to converge."""
    rng = random.Random(seed ^ 0x51C0DE)
    store = _fresh_memory_store(undo_depth=200)
    try:
        t_task = ops.create_type(store, "Task")
        f_score = ops.add_field_def(store, "type", t_task, "Score", Kind.INTEGER)
        r1 = ops.create_node(store, "RootA", type_id=t_task)
        r2 = ops.create_node(store, "RootB", type_id=t_task)
        c1 = ops.create_node(store, "Child1", r1, type_id=t_task)
        ops.set_field_value(store, c1, f_score, 10)

        clients = []
        for cid in ("cA", "cB"):
            snap = S.get_full_snapshot(store)
            clients.append({
                "id": cid,
                "seq": snap["seq"],
                "tables": copy.deepcopy(snap["tables"]),
                "temp": -1,
                "op_n": 0,
            })

        base_ms = int(datetime.now(UTC).timestamp() * 1000) + 60_000
        tick = 0

        def next_ts() -> str:
            nonlocal tick
            tick += 1
            sec, rem = divmod(base_ms + tick, 1000)
            dt = datetime.fromtimestamp(sec, tz=UTC).replace(microsecond=rem * 1000)
            return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        for rnd_idx in range(8):
            for cl in clients:
                ops_batch: list[dict[str, Any]] = []
                # Pick live nodes, branches, snapshots from the client's last known state
                live_n = [n["id"] for n in cl["tables"]["node"] if n["deleted_at"] is None and n["branch_id"] is None]
                snaps_n = [s["id"] for s in cl["tables"]["node_snapshot"]]
                snaps_db = [s["id"] for s in cl["tables"]["db_snapshot"]]
                brs = list(cl["tables"]["node_branch"])

                def add_op(op_type: str, payload: dict[str, Any]) -> None:
                    cl["op_n"] += 1
                    ops_batch.append({
                        "op_id": f"{cl['id']}-{cl['op_n']}",
                        "type": op_type,
                        "ts": next_ts(),
                        "payload": payload,
                    })

                for _ in range(rng.randint(2, 4)):
                    kind = rng.choice([
                        "node.clone", "node.create", "node.rename", "node.trash", "node.purge",
                        "node_snapshot.create", "node_snapshot.restore", "node_snapshot.delete",
                        "db_snapshot.create", "db_snapshot.restore", "db_snapshot.delete",
                        "branch.create", "branch.switch", "branch.rename",
                        "branch.promote", "branch.fork", "branch.delete",
                    ])
                    if kind == "node.clone" and live_n:
                        src = rng.choice(live_n)
                        dst = rng.choice([None, *live_n])
                        tid = cl["temp"]
                        cl["temp"] -= 1
                        add_op("node.clone", {
                            "ids": [src], "parent_id": dst,
                            "position": rng.choice([None, 0, -2]),
                            "deep": rng.choice([True, False]),
                            "temp_ids": [tid],
                        })
                        live_n.append(tid)
                    elif kind == "node.trash" and len(live_n) > 2:
                        victim = rng.choice(live_n)
                        add_op("node.trash", {"ids": [victim]})
                    elif kind == "node.purge":
                        tr = [n["id"] for n in cl["tables"]["node"] if n["deleted_at"] is not None and n["branch_id"] is None]
                        if tr:
                            add_op("node.purge", {"ids": [rng.choice(tr)]})
                    elif kind == "node.create":
                        tid = cl["temp"]
                        cl["temp"] -= 1
                        add_op("node.create", {
                            "name": f"N_{cl['id']}_{cl['op_n']}",
                            "parent_id": rng.choice([None, *live_n]) if live_n else None,
                            "temp_id": tid,
                        })
                        live_n.append(tid)
                    elif kind == "node.rename" and live_n:
                        add_op("node.rename", {
                            "node_id": rng.choice(live_n),
                            "name": f"R_{cl['id']}_{cl['op_n']}",
                        })
                    elif kind == "node_snapshot.create" and live_n:
                        tid = cl["temp"]
                        cl["temp"] -= 1
                        add_op("node_snapshot.create", {
                            "node_id": rng.choice(live_n),
                            "label": f"ns_{cl['op_n']}",
                            "temp_id": tid,
                        })
                        snaps_n.append(tid)
                    elif kind == "node_snapshot.restore" and snaps_n:
                        sid = rng.choice(snaps_n)
                        mode = rng.choice(["inplace", "copy", "branch"])
                        p: dict[str, Any] = {"snapshot_id": sid, "mode": mode}
                        if mode in ("copy", "branch"):
                            tid = cl["temp"]
                            cl["temp"] -= 1
                            p["temp_id"] = tid
                            if mode == "branch":
                                p["branch_name"] = f"rs_{cl['id']}_{cl['op_n']}"
                            else:
                                live_n.append(tid)
                        add_op("node_snapshot.restore", p)
                    elif kind == "node_snapshot.delete" and snaps_n:
                        sid = rng.choice(snaps_n)
                        add_op("node_snapshot.delete", {"snapshot_id": sid})
                        snaps_n.remove(sid)
                    elif kind == "db_snapshot.create":
                        tid = cl["temp"]
                        cl["temp"] -= 1
                        add_op("db_snapshot.create", {"label": f"db_{cl['op_n']}", "temp_id": tid})
                        snaps_db.append(tid)
                    elif kind == "db_snapshot.restore" and snaps_db:
                        sid = rng.choice(snaps_db)
                        auto = rng.choice([True, False])
                        p_db: dict[str, Any] = {"snapshot_id": sid, "auto_snapshot": auto}
                        if auto:
                            safety_tid = cl["temp"]
                            cl["temp"] -= 1
                            p_db["temp_safety_id"] = safety_tid
                            snaps_db.append(safety_tid)
                        add_op("db_snapshot.restore", p_db)
                    elif kind == "db_snapshot.delete" and snaps_db:
                        sid = rng.choice(snaps_db)
                        add_op("db_snapshot.delete", {"snapshot_id": sid})
                        snaps_db.remove(sid)
                    elif kind == "branch.create" and live_n:
                        tid = cl["temp"]
                        cl["temp"] -= 1
                        nid = rng.choice(live_n)
                        add_op("branch.create", {
                            "node_id": nid,
                            "name": f"br_{cl['id']}_{cl['op_n']}",
                            "switch": rng.choice([True, False]),
                            "temp_id": tid,
                        })
                        brs.append({"id": tid, "node_id": nid, "name": f"br_{cl['id']}_{cl['op_n']}", "is_active": 0})
                    elif kind == "branch.switch" and brs:
                        b = rng.choice(brs)
                        add_op("branch.switch", {"node_id": b["node_id"], "branch_id": b["id"]})
                    elif kind == "branch.rename" and brs:
                        b = rng.choice(brs)
                        add_op("branch.rename", {"branch_id": b["id"], "name": f"rb_{cl['id']}_{cl['op_n']}"})
                    elif kind == "branch.promote" and brs:
                        b = rng.choice(brs)
                        tid = cl["temp"]
                        cl["temp"] -= 1
                        add_op("branch.promote", {"branch_id": b["id"], "temp_snapshot_id": tid})
                    elif kind == "branch.fork" and brs:
                        b = rng.choice(brs)
                        tid = cl["temp"]
                        cl["temp"] -= 1
                        add_op("branch.fork", {"branch_id": b["id"], "temp_id": tid})
                    elif kind == "branch.delete" and brs:
                        b = rng.choice(brs)
                        add_op("branch.delete", {"branch_id": b["id"]})

                if ops_batch:
                    res1 = S.apply_sync_ops(store, cl["id"], ops_batch)
                    # Idempotency: replaying the exact same batch must return duplicate status & not corrupt DB
                    if rng.random() < 0.35:
                        res2 = S.apply_sync_ops(store, cl["id"], ops_batch)
                        assert res2["seq"] == res1["seq"], (
                            f"Replay advanced seq at seed={seed} rnd={rnd_idx}: {res1['seq']} -> {res2['seq']}"
                        )
                        assert all(r.get("duplicate") is True for r in res2["results"]), (
                            f"Replay not duplicate at seed={seed} rnd={rnd_idx}: {res2}"
                        )
                    _assert_invariants(store, f"seed={seed} rnd={rnd_idx} push({cl['id']})", allow_missing_required=True)

            # Every client pulls incremental delta (or full snapshot) and MUST match server state exactly!
            full = S.get_full_snapshot(store)
            canon_srv = _canonical_tables(full["tables"])
            for cl in clients:
                delta = S.get_changes_since(store, cl["seq"])
                if delta.get("full"):
                    cl["tables"] = copy.deepcopy(delta["tables"])
                else:
                    cl["tables"] = _apply_changes(cl["tables"], delta["changes"])
                cl["seq"] = delta["seq"]
                assert _canonical_tables(cl["tables"]) == canon_srv, (
                    f"Client {cl['id']} delta drift at seed={seed} rnd={rnd_idx}"
                )
    finally:
        store.close()


# =============================================================================
# 4. Deterministic regression tests for bugs discovered by the 10k campaign
# =============================================================================

def test_regression_diff_slash_in_node_name_not_marked_moved(store: Store) -> None:
    root = ops.create_node(store, "Root")
    child = ops.create_node(store, "Plain", root)
    sid = V.create_node_snapshot(store, root, "before")
    ops.rename_node(store, child, "a/b/c")
    diff = V.diff_node_snapshot(store, sid)
    assert len(diff.nodes) == 1
    assert diff.nodes[0].moved_from is None
    assert diff.nodes[0].old_name == "Plain"
    assert diff.nodes[0].new_name == "a/b/c"


def test_regression_diff_string_to_empty_spreadsheet_not_skipped(store: Store) -> None:
    t = ops.create_type(store, "T")
    did = ops.add_field_def(store, "type", t, "Data", Kind.STRING)
    n = ops.create_node(store, "N", type_id=t)
    ops.set_field_value(store, n, did, "hello")
    sid = V.create_node_snapshot(store, n, "before")
    ops.delete_field_def(store, did)
    did2 = ops.add_field_def(store, "type", t, "Data", Kind.SPREADSHEET)
    ops.update_sheet(store, n, did2, Sheet.empty())
    diff = V.diff_node_snapshot(store, sid)
    assert not diff.is_empty
    assert len(diff.nodes) == 1
    assert any(fd.name == "Data" for fd in diff.nodes[0].field_diffs)


def test_regression_branch_stash_clone_updates_node_link_value_num(store: Store) -> None:
    t = ops.create_type(store, "T")
    ref = ops.add_field_def(store, "type", t, "Ref", Kind.NODE_LINK)
    p = ops.create_node(store, "P", type_id=t)
    c1 = ops.create_node(store, "C1", p, type_id=t)
    c2 = ops.create_node(store, "C2", p, type_id=t)
    ops.set_field_value(store, c1, ref, c2)
    V.create_branch(store, p, "alt", switch=True)
    for r in store.read(
        "SELECT value_text, value_num FROM field_value WHERE field_def_id = ?", (ref,)
    ):
        assert r["value_num"] == float(int(r["value_text"]))


def test_regression_multiline_names_rejected_and_labels_sanitized(store: Store) -> None:
    n = ops.create_node(store, "Root")
    sid = V.create_node_snapshot(store, n, "line1\nline2")
    with pytest.raises(TreenodeError):
        V.restore_node_snapshot(store, sid, mode="copy", copy_name="bad\nname")
    copied = V.restore_node_snapshot(store, sid, mode="copy")
    assert "\n" not in store.get("node", copied)["name"]

    bid = V.create_branch(store, n, "alt", switch=True)
    with pytest.raises(TreenodeError):
        V.fork_branch_to_sibling(store, bid, name="bad\r\nname")


def test_regression_unicode_branch_name_casefold_conflict(store: Store) -> None:
    n = ops.create_node(store, "Root")
    V.create_branch(store, n, "straße", switch=False)
    with pytest.raises(TreenodeError):
        V.create_branch(store, n, "STRASSE", switch=False)
    V.create_branch(store, n, "Café", switch=False)
    with pytest.raises(TreenodeError):
        V.create_branch(store, n, "café", switch=False)


def test_regression_sync_retry_after_error_op_is_idempotent(store: Store) -> None:
    n = ops.create_node(store, "Root")
    b = V.create_branch(store, n, "alt", switch=True)
    main_b = next(x.id for x in V.list_branches(store, n) if x.name == "main")
    batch = [
        {"op_id": "op-1", "type": "branch.delete", "ts": "2030-01-01T00:00:01.000000Z", "payload": {"branch_id": b}},
        {"op_id": "op-2", "type": "branch.switch", "ts": "2030-01-01T00:00:02.000000Z", "payload": {"node_id": n, "branch_id": main_b}},
    ]
    r1 = S.apply_sync_ops(store, "c1", batch)
    assert r1["results"][0]["status"] == "error"
    assert r1["results"][1]["status"] == "applied"
    assert store.get("node_branch", b) is not None
    # Retrying the same batch must NOT delete branch `b` now that it's inactive!
    r2 = S.apply_sync_ops(store, "c1", batch)
    assert r2["seq"] == r1["seq"]
    assert all(r.get("duplicate") is True for r in r2["results"])
    assert store.get("node_branch", b) is not None


def test_regression_db_snapshot_sync_uses_row_stamp_and_maps_safety_id(store: Store) -> None:
    ops.create_node(store, "Root")
    # After the local write above: a restore older than any write is skipped (S28).
    now_dt = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=2)
    ts1 = now_dt.replace(microsecond=123456).isoformat().replace("+00:00", "Z")
    r1 = S.apply_sync_ops(store, "c1", [
        {"op_id": "db-1", "type": "db_snapshot.create", "ts": ts1, "payload": {"label": "s1", "temp_id": -1}},
    ])
    sid = r1["id_map"]["db_snapshot"]["-1"]
    assert store.read_one("SELECT created_at FROM db_snapshot WHERE id = ?", (sid,))["created_at"] == ts1

    ts2 = now_dt.replace(microsecond=654321).isoformat().replace("+00:00", "Z")
    ts3 = now_dt.replace(microsecond=777777).isoformat().replace("+00:00", "Z")
    r2 = S.apply_sync_ops(store, "c1", [
        {"op_id": "db-2", "type": "db_snapshot.restore", "ts": ts2,
         "payload": {"snapshot_id": -1, "auto_snapshot": True, "temp_safety_id": -2}},
        {"op_id": "db-3", "type": "db_snapshot.delete", "ts": ts3,
         "payload": {"snapshot_id": -2}},
    ])
    assert r2["results"][0]["status"] == "applied"
    assert r2["results"][1]["status"] == "applied"
    assert "-2" in r2["id_map"]["db_snapshot"]
    assert store.read_one("SELECT id FROM db_snapshot WHERE id = ?", (r2["id_map"]["db_snapshot"]["-2"],)) is None


def test_regression_multi_root_clone_and_restore_negative_position_preserves_order(store: Store) -> None:
    a = ops.create_node(store, "A")
    b = ops.create_node(store, "B")
    c = ops.create_node(store, "C")
    cloned = ops.clone_nodes(store, [a, b, c], None, position=-5, deep=True)
    assert [store.get("node", nid)["position"] for nid in cloned] == [0, 1, 2]
    assert [store.get("node", nid)["name"] for nid in cloned] == ["A", "B", "C"]

    ops.trash_nodes(store, cloned)
    restored = ops.restore_nodes_to(store, cloned, None, position=-3)
    assert [store.get("node", nid)["position"] for nid in restored] == [0, 1, 2]
    assert [store.get("node", nid)["name"] for nid in restored] == ["A", "B", "C"]


def test_regression_set_notes_normalizes_crlf_and_diff_detects_trailing_newline(store: Store) -> None:
    n = ops.create_node(store, "N")
    ops.set_notes(store, n, "line1\r\nline2")
    assert store.get("node", n)["notes"] == "line1\nline2"
    sid = V.create_node_snapshot(store, n, "s1")
    ops.set_notes(store, n, "line1\nline2\n")
    diff = V.diff_node_snapshot(store, sid)
    assert not diff.is_empty
    assert diff.nodes[0].notes_diff


def test_regression_deep_clone_sync_maps_descendants_and_adhoc_defs_and_trashed_parent(store: Store) -> None:
    p = ops.create_node(store, "Parent")
    c = ops.create_node(store, "Child", p)
    ad = ops.add_field_def(store, "node", c, "Custom", Kind.STRING)
    ops.set_field_value(store, c, ad, "orig")
    gone_parent = ops.create_node(store, "GoneParent")
    ops.trash_nodes(store, [gone_parent])

    res = S.apply_sync_ops(store, "c1", [
        {
            "op_id": "cl-1", "type": "node.clone", "ts": "2030-01-01T00:00:01.000000Z",
            "payload": {
                "ids": [p], "parent_id": gone_parent, "position": 0, "deep": True,
                "temp_ids": [-10], "temp_node_ids": [-10, -11], "temp_def_ids": [-20],
            },
        },
        {
            "op_id": "cl-2", "type": "node.rename", "ts": "2030-01-01T00:00:02.000000Z",
            "payload": {"node_id": -11, "name": "RenamedClonedChild"},
        },
        {
            "op_id": "cl-3", "type": "field_value.set", "ts": "2030-01-01T00:00:03.000000Z",
            "payload": {"node_id": -11, "def_id": -20, "value": "edited"},
        },
    ])
    assert all(r["status"] == "applied" for r in res["results"])
    cloned_child = res["id_map"]["node"]["-11"]
    cloned_def = res["id_map"]["field_def"]["-20"]
    assert store.get("node", cloned_child)["name"] == "RenamedClonedChild"
    assert ops.node_values(store, cloned_child)[cloned_def] == "edited"


