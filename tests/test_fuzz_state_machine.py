"""Randomized state-machine / property-based fuzzer for Store, ops, versioning, and undo/redo.

Exercises interleaved tree edits, types/fields/links/spreadsheets, tags, bookmarks,
branches (including nested), node snapshots, whole-DB snapshots, and undo/redo,
asserting strict invariants after every single step:
  1. `check(store)` reports zero structural/field/link/tag/branch errors.
  2. `store.index` matches a freshly rebuilt `NodeIndex(store.conn)` exactly.
  3. Undo N steps -> Redo N steps reproduces the EXACT SQLite table state.
  4. Read paths (queries, rollups, tag counts, diffs) never crash.
"""

from __future__ import annotations

import random
from typing import Any

import pytest
from conftest import fuzz_seeds

from treenode.core import ops
from treenode.core import typesys as T
from treenode.core import versioning as V
from treenode.core import wikilinks
from treenode.core.check import check
from treenode.core.fields import Kind
from treenode.core.index import NodeIndex
from treenode.core.query import run_query
from treenode.core.rollup import rollups
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from treenode.core.tagops import all_tags, rename_tag
from treenode.db.schema import ROOT_TYPE_ID
from treenode.errors import TreenodeError
from treenode.io import export_text, import_text

# Tables whose exact row contents must round-trip across undo/redo.
_DATA_TABLES = (
    "type",
    "type_default_tag",
    "node",
    "field_def",
    "field_value",
    "node_tag",
    "bookmark",
    "saved_search",
    "node_branch",
    "node_snapshot",
    "db_snapshot",
)


def _dump_db(store: Store) -> dict[str, list[tuple[Any, ...]]]:
    snap: dict[str, list[tuple[Any, ...]]] = {}
    for tbl in _DATA_TABLES:
        rows = [tuple(r) for r in store.conn.execute(f'SELECT * FROM "{tbl}"').fetchall()]
        rows.sort(key=lambda t: tuple("" if x is None else str(x) for x in t))
        snap[tbl] = rows
    return snap


def _assert_invariants(store: Store, step_desc: str) -> None:
    issues = [i for i in check(store) if i.kind != "broken_wikilink"]
    assert not issues, f"Integrity issue after {step_desc}: {issues}"

    fresh = NodeIndex(store.conn)
    assert set(store.index.entries) == set(fresh.entries), f"Index entry set mismatch after {step_desc}"
    for nid, e in fresh.entries.items():
        cur = store.index.entries[nid]
        assert (
            cur.parent_id == e.parent_id
            and cur.position == e.position
            and cur.name == e.name
            and cur.type_id == e.type_id
            and cur.deleted_at == e.deleted_at
            and cur.branch_id == e.branch_id
        ), f"Index drift on node {nid} after {step_desc}: live={cur} fresh={e}"
    assert list(store.index.walk()) == list(fresh.walk()), f"Index walk mismatch after {step_desc}"


def _run_fuzz_seed(seed: int, steps: int = 120) -> None:
    rng = random.Random(seed)
    store = Store.open(":memory:", undo_depth=500)
    counter = 0

    def next_label(prefix: str) -> str:
        nonlocal counter
        counter += 1
        return f"{prefix}_{counter}"

    def live_ids() -> list[int]:
        return list(store.index.walk())

    def custom_types() -> list[int]:
        return [t.id for t in T.all_types(store) if not t.builtin]

    tags_pool = ["alpha", "beta", "proj/sub", "urgent", "idea"]

    history_log: list[str] = []

    for step in range(steps):
        live = live_ids()
        # Bias toward building up a tree early so later ops have rich targets
        if len(live) < 4:
            op = "create_node"
        else:
            op = rng.choices(
                population=[
                    "create_node", "rename_node", "set_notes", "move_nodes",
                    "shift_nodes", "indent_outdent", "clone_nodes", "sort_children",
                    "trash_node", "restore_trash", "purge_trash", "empty_trash",
                    "create_type", "rename_move_type", "delete_type", "change_type",
                    "add_type_field", "add_adhoc_field", "update_field_def", "override_field",
                    "set_field", "clear_field", "move_field", "promote_field", "delete_adhoc_field",
                    "edit_sheet", "tag_op", "rename_tag", "bookmark_op",
                    "create_branch", "switch_branch", "rename_branch",
                    "promote_branch", "fork_branch", "delete_branch",
                    "node_snap_create", "node_snap_restore", "node_snap_delete",
                    "db_snap_create", "db_snap_restore", "db_snap_delete",
                    "io_roundtrip", "undo_redo_burst", "read_checks",
                ],
                weights=[
                    12, 5, 5, 6,
                    4, 4, 4, 3,
                    6, 3, 3, 2,
                    4, 3, 2, 5,
                    4, 6, 3, 3,
                    10, 3, 3, 2, 2,
                    4, 5, 3, 4,
                    7, 8, 3,
                    3, 3, 3,
                    5, 5, 2,
                    3, 3, 2,
                    2, 6, 4,
                ],
                k=1,
            )[0]

        desc = f"seed={seed} step={step} op={op}"
        try:
            if op == "create_node":
                parent = rng.choice([None, *live]) if live else None
                tids = [t.id for t in T.all_types(store)]
                tid = rng.choice([None, *tids])
                tag = f" #{rng.choice(tags_pool)}" if rng.random() < 0.4 else ""
                notes = f"note #{rng.choice(tags_pool)}" if rng.random() < 0.3 else ""
                ops.create_node(store, next_label("N") + tag, parent, type_id=tid, notes=notes)

            elif op == "rename_node" and live:
                nid = rng.choice(live)
                tag = f" #{rng.choice(tags_pool)}" if rng.random() < 0.5 else ""
                ops.rename_node(store, nid, next_label("Ren") + tag)

            elif op == "set_notes" and live:
                nid = rng.choice(live)
                target_link = f" [[#{rng.choice(live)}]]" if rng.random() < 0.4 else ""
                tag = f" #{rng.choice(tags_pool)}" if rng.random() < 0.5 else ""
                ops.set_notes(store, nid, f"Body {step}{tag}{target_link}")

            elif op == "move_nodes" and len(live) >= 2:
                k = rng.randint(1, min(3, len(live) - 1))
                srcs = rng.sample(live, k)
                bad = set(srcs)
                for s_id in srcs:
                    bad.update(store.index.descendants(s_id))
                cands = [None, *[x for x in live if x not in bad]]
                dst = rng.choice(cands)
                ops.move_nodes(store, srcs, dst)

            elif op == "shift_nodes" and live:
                k = rng.randint(1, min(2, len(live)))
                ops.shift_nodes(store, rng.sample(live, k), rng.choice([-1, 1]))

            elif op == "indent_outdent" and live:
                nid = rng.choice(live)
                if rng.random() < 0.5:
                    ops.indent_nodes(store, [nid])
                else:
                    ops.outdent_nodes(store, [nid])

            elif op == "clone_nodes" and live:
                src = rng.choice(live)
                dst = rng.choice([None, *live])
                ops.clone_nodes(store, [src], dst, deep=rng.random() < 0.7)

            elif op == "sort_children" and live:
                parent = rng.choice([None, *live])
                ops.sort_children(
                    store, parent, rng.choice(["name", "type", "created", "modified"]),
                    descending=rng.random() < 0.5,
                )

            elif op == "trash_node" and len(live) > 2:
                k = rng.randint(1, min(2, len(live) - 1))
                ops.trash_nodes(store, rng.sample(live, k))

            elif op == "restore_trash":
                trashed = ops.trash_items(store)
                if trashed:
                    if rng.random() < 0.5:
                        ops.restore_nodes(store, [rng.choice(trashed)["id"]])
                    else:
                        ops.restore_batch(store, rng.choice(trashed)["deleted_batch"])

            elif op == "purge_trash":
                trashed = ops.trash_items(store)
                if trashed:
                    ops.purge_nodes(store, [rng.choice(trashed)["id"]])

            elif op == "empty_trash":
                if ops.trash_items(store):
                    ops.empty_trash(store)

            elif op == "create_type":
                parent = rng.choice([t.id for t in T.all_types(store)])
                tid = ops.create_type(store, next_label("T"), parent)
                if rng.random() < 0.4:
                    ops.set_type_default_tags(store, tid, [rng.choice(tags_pool)])

            elif op == "rename_move_type":
                ct = custom_types()
                if ct:
                    tid = rng.choice(ct)
                    choice = rng.randint(0, 2)
                    if choice == 0:
                        ops.rename_type(store, tid, next_label("TRen"))
                    elif choice == 1:
                        sub = set(T.type_subtree(store, tid))
                        cands = [t.id for t in T.all_types(store) if t.id not in sub]
                        if cands:
                            ops.move_type(store, tid, rng.choice(cands), None)
                    else:
                        cands = [None, *[t.id for t in T.all_types(store)]]
                        ops.set_type_child_type(store, tid, rng.choice(cands))

            elif op == "delete_type":
                ct = custom_types()
                if ct:
                    ops.delete_type(store, rng.choice(ct), reassign=True)

            elif op == "change_type" and live:
                k = rng.randint(1, min(2, len(live)))
                tid = rng.choice([t.id for t in T.all_types(store)])
                ops.change_node_type(store, rng.sample(live, k), tid)

            elif op == "add_type_field":
                ct = custom_types()
                if ct:
                    tid = rng.choice(ct)
                    kind = rng.choice([
                        Kind.STRING, Kind.INTEGER, Kind.CURRENCY, Kind.BOOLEAN,
                        Kind.ENUM, Kind.NODE_LINK, Kind.SPREADSHEET,
                    ])
                    kw: dict[str, Any] = {}
                    if kind is Kind.ENUM:
                        kw["enum_values"] = ["a", "b", "c"]
                    elif kind in (Kind.INTEGER, Kind.CURRENCY) and rng.random() < 0.5:
                        kw["rollup"] = rng.choice(["sum", "avg", "count"])
                    ops.add_field_def(store, "type", tid, next_label("tf"), kind, **kw)

            elif op == "add_adhoc_field" and live:
                nid = rng.choice(live)
                kind = rng.choice([
                    Kind.STRING, Kind.INTEGER, Kind.CURRENCY, Kind.BOOLEAN,
                    Kind.ENUM, Kind.NODE_LINK, Kind.SPREADSHEET,
                ])
                kw = {"enum_values": ["x", "y"]} if kind is Kind.ENUM else {}
                ops.add_field_def(store, "node", nid, next_label("af"), kind, **kw)

            elif op == "update_field_def":
                base_defs = store.read("SELECT id, kind FROM field_def WHERE overrides_def_id IS NULL")
                if base_defs:
                    pick = rng.choice(base_defs)
                    if rng.random() < 0.5:
                        ops.update_field_def(store, pick["id"], name=next_label("fren"))
                    else:
                        ops.update_field_def(store, pick["id"], kind=rng.choice([Kind.STRING, Kind.TEXT, Kind.FLOAT]))

            elif op == "override_field":
                ct = custom_types()
                if ct:
                    tid = rng.choice(ct)
                    eff = [d for d in T.effective_type_fields(store, tid) if d.owner_id != tid]
                    if eff:
                        base = rng.choice(eff)
                        if rng.random() < 0.5:
                            ops.set_field_override(store, tid, base.id, default_value=None)
                        else:
                            ops.set_field_override(store, tid, base.id)

            elif op == "set_field" and live:
                nid = rng.choice(live)
                fdefs = ops.node_fields(store, nid)
                if fdefs:
                    d = rng.choice(fdefs)
                    if d.kind is Kind.STRING:
                        ops.set_field_value(store, nid, d.id, f"val #{rng.choice(tags_pool)}")
                    elif d.kind is Kind.INTEGER:
                        ops.set_field_value(store, nid, d.id, str(rng.randint(-50, 200)))
                    elif d.kind is Kind.CURRENCY:
                        ops.set_field_value(store, nid, d.id, f"{rng.randint(1, 500)} {rng.choice(['AUD', 'USD'])}")
                    elif d.kind is Kind.BOOLEAN:
                        ops.set_field_value(store, nid, d.id, rng.choice([True, False]))
                    elif d.kind is Kind.ENUM and d.enum_values:
                        ops.set_field_value(store, nid, d.id, rng.choice(d.enum_values))
                    elif d.kind is Kind.NODE_LINK:
                        ops.set_field_value(store, nid, d.id, rng.choice(live))
                    elif d.kind is Kind.SPREADSHEET:
                        sh = Sheet.empty().set_cell(0, 0, str(rng.randint(1, 20))).set_cell(0, 1, "=A1*2")
                        ops.update_sheet(store, nid, d.id, sh)

            elif op == "clear_field" and live:
                nid = rng.choice(live)
                vals = ops.node_values(store, nid)
                if vals:
                    ops.clear_field_value(store, nid, rng.choice(list(vals)))

            elif op == "move_field" and len(live) >= 2:
                src = rng.choice(live)
                dst = rng.choice([x for x in live if x != src])
                fdefs = ops.node_fields(store, src)
                if fdefs:
                    ops.move_field_to_node(store, src, rng.choice(fdefs).id, dst)

            elif op == "promote_field" and live:
                nid = rng.choice(live)
                adhoc = [d for d in ops.node_fields(store, nid) if d.is_adhoc]
                if adhoc:
                    ops.promote_field(store, rng.choice(adhoc).id)

            elif op == "delete_adhoc_field" and live:
                nid = rng.choice(live)
                adhoc = [d for d in ops.node_fields(store, nid) if d.is_adhoc]
                if adhoc:
                    ops.delete_field_def(store, rng.choice(adhoc).id)

            elif op == "edit_sheet" and live:
                nid = rng.choice(live)
                sheets = ops.spreadsheet_fields(store, nid)
                if sheets:
                    d = rng.choice(sheets)
                    cur = ops.node_values(store, nid).get(d.id)
                    sh = cur if isinstance(cur, Sheet) else Sheet.empty()
                    sh = sh.set_cell(rng.randint(0, 3), rng.randint(0, 2), str(rng.randint(1, 100)))
                    ops.update_sheet(store, nid, d.id, sh)

            elif op == "tag_op" and live:
                nid = rng.choice(live)
                if rng.random() < 0.7:
                    ops.add_manual_tags(store, [nid], [rng.choice(tags_pool)])
                else:
                    ops.remove_manual_tags(store, [nid], [rng.choice(tags_pool)])

            elif op == "rename_tag":
                t1, t2 = rng.sample(tags_pool, 2)
                rename_tag(store, t1, t2)

            elif op == "bookmark_op" and live:
                bms = store.read("SELECT id FROM bookmark")
                if bms and rng.random() < 0.4:
                    ops.delete_bookmark(store, rng.choice(bms)["id"])
                else:
                    ops.set_bookmark(store, rng.choice(live), name=next_label("bm"))

            elif op == "create_branch" and live:
                nid = rng.choice(live)
                V.create_branch(store, nid, next_label("br"), switch=rng.random() < 0.7)

            elif op == "switch_branch" and live:
                brs = store.read("SELECT id, node_id FROM node_branch WHERE is_active = 0")
                live_brs = [b for b in brs if store.index.is_live(b["node_id"])]
                if live_brs:
                    pick = rng.choice(live_brs)
                    V.switch_branch(store, pick["node_id"], pick["id"])

            elif op == "rename_branch":
                brs = store.read("SELECT id, node_id, name FROM node_branch WHERE name != 'main'")
                live_brs = [b for b in brs if store.index.is_live(b["node_id"])]
                if live_brs:
                    pick = rng.choice(live_brs)
                    V.rename_branch(store, pick["id"], next_label("brren"))

            elif op == "promote_branch":
                brs = store.read("SELECT id, node_id FROM node_branch WHERE name != 'main'")
                live_brs = [b for b in brs if store.index.is_live(b["node_id"])]
                if live_brs:
                    V.promote_branch(store, rng.choice(live_brs)["id"])

            elif op == "fork_branch":
                brs = store.read("SELECT id, node_id FROM node_branch")
                live_brs = [b for b in brs if store.index.is_live(b["node_id"])]
                if live_brs:
                    V.fork_branch_to_sibling(store, rng.choice(live_brs)["id"])

            elif op == "delete_branch":
                brs = store.read("SELECT id, node_id FROM node_branch WHERE is_active = 0")
                live_brs = [b for b in brs if store.index.is_live(b["node_id"])]
                if live_brs:
                    V.delete_branch(store, rng.choice(live_brs)["id"])

            elif op == "node_snap_create" and live:
                V.create_node_snapshot(store, rng.choice(live), next_label("ns"))

            elif op == "node_snap_restore":
                snaps = store.read("SELECT id, node_id FROM node_snapshot")
                live_snaps = [s for s in snaps if store.index.is_live(s["node_id"])]
                if live_snaps:
                    pick = rng.choice(live_snaps)
                    mode = rng.choice(["inplace", "branch", "copy"])
                    bname = next_label("sbr") if mode == "branch" else None
                    V.restore_node_snapshot(store, pick["id"], mode=mode, branch_name=bname)

            elif op == "node_snap_delete":
                snaps = store.read("SELECT id FROM node_snapshot")
                if snaps:
                    V.delete_node_snapshot(store, rng.choice(snaps)["id"])

            elif op == "db_snap_create":
                # Keep DB snapshot count small so fuzzing stays fast
                if store.scalar("SELECT COUNT(*) FROM db_snapshot") < 3:
                    V.create_db_snapshot(store, next_label("dbs"))

            elif op == "db_snap_restore":
                snaps = V.list_db_snapshots(store)
                if snaps:
                    V.restore_db_snapshot(store, rng.choice(snaps).id, auto_snapshot=rng.random() < 0.3)

            elif op == "db_snap_delete":
                snaps = V.list_db_snapshots(store)
                if snaps:
                    V.delete_db_snapshot(store, rng.choice(snaps).id)

            elif op == "io_roundtrip" and live and len(live) < 25:
                fmt = rng.choice(["json", "csv", "md", "opml", "txt"])
                sub_root = rng.choice(live)
                exported = export_text(store, fmt, [sub_root])
                if exported.strip():
                    import_text(store, fmt, exported, None)

            elif op == "undo_redo_burst":
                before = _dump_db(store)
                n_undo = rng.randint(1, 5)
                undone = 0
                for _ in range(n_undo):
                    if store.undo() is None:
                        break
                    undone += 1
                    _assert_invariants(store, f"{desc} (undo #{undone})")
                for r in range(undone):
                    lbl = store.redo()
                    assert lbl is not None, f"Redo failed at #{r + 1}/{undone} after {desc}"
                    _assert_invariants(store, f"{desc} (redo #{r + 1})")
                assert _dump_db(store) == before, (
                    f"Undo/redo round-trip diverged after {desc}!\nHistory: {history_log[-10:]}"
                )

            elif op == "read_checks" and live:
                all_tags(store)
                run_query(store, f"#{rng.choice(tags_pool)}")
                run_query(store, "is:trashed")
                run_query(store, "-is:trashed")
                nid = rng.choice(live)
                rollups(store, nid)
                wikilinks.backlinks(store, nid)
                brs = V.list_branches(store, nid)
                if len(brs) >= 2:
                    V.diff_branches(store, nid, brs[0].id, brs[1].id)
                snaps = store.read("SELECT id, node_id FROM node_snapshot")
                for sn in snaps[:2]:
                    if store.index.is_live(sn["node_id"]):
                        V.diff_node_snapshot(store, sn["id"])
                dbs = V.list_db_snapshots(store)
                if dbs:
                    V.diff_db_snapshot(store, dbs[0].id)

        except TreenodeError:
            # Expected domain validation errors (e.g., name conflict, outdent top-level)
            pass

        history_log.append(desc)
        _assert_invariants(store, desc)

    # Final full undo-all -> redo-all round-trip across the entire session!
    final_state = _dump_db(store)
    total_undone = 0
    while store.undo() is not None:
        total_undone += 1
        _assert_invariants(store, f"seed={seed} final-undo #{total_undone}")
    assert total_undone > 0
    for i in range(total_undone):
        assert store.redo() is not None, f"seed={seed} final-redo failed at #{i + 1}/{total_undone}"
        _assert_invariants(store, f"seed={seed} final-redo #{i + 1}")
    assert _dump_db(store) == final_state, (
        f"seed={seed}: full undo-all/redo-all diverged from final state!"
    )
    store.close()


@pytest.mark.parametrize("seed", fuzz_seeds([1, 2, 3, 4, 5]))
def test_fuzz_state_machine_and_undo_invariants(seed: int):
    _run_fuzz_seed(seed, steps=120)


def test_fuzz_spreadsheet_evaluator_and_extreme_formulas():
    rng = random.Random(42)
    extreme = [
        "=1e99999999",
        "=5e99+6e99",
        "=SUM(5e99, 6e99)",
        "=AVG(1e99, 1e99)",
        "=STDEV(1e99, -1e99)",
        "=MOD(1e99, 1)",
        "=MOD(5, 0)",
        "=10^1000",
        "=10^1001",
        "=(-2)^0.5",
        "=0^(-1)",
        "=SQRT(-1)",
        "=ROUND(1/3, -100)",
        "=ROUND(1e25, 10)",
        "=LEFT(\"abc\", 999999999999999999999999)",
        "=MID(\"abc\", 999999999999999999999999, 5)",
        "=COUNTBLANK(A1:ZZ10000)",
        "=SUM(A1:ZZ10000)",
        "=" + "(" * 150 + "1" + ")" * 150,
    ]
    sh = Sheet.empty()
    for i, f in enumerate(extreme):
        sh = sh.set_cell(i, 0, f)
    ev = sh.evaluate()
    assert ev["A1"].display == "#NUM!" and ev["A1"].is_error
    assert ev["A2"].display == "#NUM!" and ev["A2"].is_error
    assert ev["A3"].display == "#NUM!" and ev["A3"].is_error

    # Exponential string-doubling bomb must cap cleanly with #VALUE! instead of OOM
    bomb = Sheet.empty().set_cell(0, 0, "0123456789")
    for r in range(1, 22):
        bomb = bomb.set_cell(r, 0, f"=A{r}&A{r}")
    ev_bomb = bomb.evaluate()
    assert ev_bomb["A22"].display == "#VALUE!" and ev_bomb["A22"].is_error

    # Raw literal with huge exponent must not raise decimal.Overflow
    huge_lit = Sheet.empty().set_cell(0, 0, "1e99999999").set_cell(1, 0, "1e99999999%")
    ev_lit = huge_lit.evaluate()
    assert ev_lit["A1"].display == "1e99999999" and not ev_lit["A1"].is_error
    assert ev_lit["A2"].display == "1e99999999%" and not ev_lit["A2"].is_error

    # Random structural + formula fuzzing
    pool = extreme[:6] + ["=A1+B1", "=SUM(A1:C4)", "=IF(A1>0,B1,0)", "42", "0", "", "txt", "'123"]
    for _ in range(150):
        op = rng.choice(["set", "ins_r", "del_r", "ins_c", "del_c", "paste", "clear", "csv", "json"])
        if op == "set":
            sh = sh.set_cell(rng.randint(0, 12), rng.randint(0, 5), rng.choice(pool))
        elif op == "ins_r":
            sh = sh.insert_row(rng.randint(0, 12))
        elif op == "del_r":
            sh = sh.delete_row(rng.randint(0, 12))
        elif op == "ins_c":
            sh = sh.insert_col(rng.randint(0, 5))
        elif op == "del_c":
            sh = sh.delete_col(rng.randint(0, 5))
        elif op == "paste":
            blk = [["=A1+$B$2", "5"], ["10", "=SUM(A1:A2)"]]
            sh = sh.paste_block(
                rng.randint(0, 8), rng.randint(0, 3), blk,
                src_origin=(0, 0), dest_end=(rng.randint(0, 10), rng.randint(0, 4)),
            )
        elif op == "clear":
            sh = sh.clear_range(rng.randint(0, 5), rng.randint(0, 3), rng.randint(0, 10), rng.randint(0, 4))
        elif op == "csv":
            Sheet.from_csv(sh.to_csv(evaluated=rng.random() < 0.5)).evaluate()
        elif op == "json":
            assert Sheet.loads(sh.dumps()) == sh
        sh.evaluate()
