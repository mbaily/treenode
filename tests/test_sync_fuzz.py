"""Randomized multi-client offline/online sync fuzz tests.

Simulates multiple offline clients and a live TUI session concurrently mutating
the same SQLite database, pushing out-of-order batches with retries/duplicates,
and verifying:
  1. Eventual convergence across incremental delta pulls and full snapshots.
  2. Strict SQLite structural integrity (`core.check.check(store) == []`).
  3. Field-level LWW determinism regardless of push arrival order.
  4. Full idempotency on duplicate `op_id` replays.
"""

from __future__ import annotations

import copy
import random
from typing import Any

import pytest
from conftest import fuzz_seeds

from treenode.core import ops
from treenode.core import sync as S
from treenode.core.check import check
from treenode.core.fields import Kind
from treenode.core.sheet import Sheet
from treenode.core.store import Store


def _pk_tuple(table: str, row: dict[str, Any]) -> tuple[Any, ...]:
    if table == "type_default_tag":
        return (row["type_id"], row["tag"])
    if table == "node_tag":
        return (row["node_id"], row["tag"], row["source"])
    if table == "field_value":
        return (row["node_id"], row["field_def_id"])
    return (row["id"],)


def _apply_changes_to_tables(
    tables: dict[str, list[dict[str, Any]]],
    changes: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Mirror frontend `applyServerChanges` in Python to verify delta pull fidelity."""
    out = {k: [dict(r) for r in v] for k, v in tables.items()}
    for ch in changes:
        tbl = ch["table"]
        if tbl not in out:
            continue
        pk = ch["pk"]
        key = _pk_tuple(tbl, pk)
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


@pytest.mark.parametrize("seed", fuzz_seeds([20261127]))
def test_randomized_multiclient_offline_online_sync_fuzz(tmp_path, seed):
    rng = random.Random(seed)
    db_path = tmp_path / "fuzz.db"

    srv_store = Store.open(db_path, session="server")
    tui_store = Store.open(db_path, session="tui")

    try:
        # Seed initial tree + custom type + field defs
        t_task = ops.create_type(srv_store, "Task")
        f_score = ops.add_field_def(srv_store, "type", t_task, "Score", Kind.INTEGER)
        f_note = ops.add_field_def(srv_store, "type", t_task, "Summary", Kind.STRING)
        r1 = ops.create_node(srv_store, "RootA", type_id=t_task)
        r2 = ops.create_node(srv_store, "RootB", type_id=t_task)
        c1 = ops.create_node(srv_store, "Child1", r1, type_id=t_task)
        sh_did = ops.add_field_def(srv_store, "node", r1, "Calc", Kind.SPREADSHEET)
        ops.update_sheet(srv_store, r1, sh_did, Sheet.empty().set_cell(0, 0, "10"))
        tui_store.sync()

        # Three simulated clients tracking their own seq + replicated table mirror
        clients = []
        for cid in ("client-alpha", "client-beta", "client-gamma"):
            snap = S.get_full_snapshot(srv_store)
            clients.append({
                "id": cid,
                "seq": snap["seq"],
                "tables": copy.deepcopy(snap["tables"]),
                "outbox": [],
                "next_temp": -1,
                "known_nodes": [r1, r2, c1],
                "op_seq": 0,
            })

        from datetime import datetime, timezone
        base_ms = int(datetime.now(timezone.utc).timestamp() * 1000) + 60_000
        tick = 0

        def next_ts() -> str:
            nonlocal tick
            tick += 1
            sec, rem = divmod(base_ms + tick, 1000)
            dt = datetime.fromtimestamp(sec, tz=timezone.utc).replace(microsecond=rem * 1000)
            return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        # Run 12 rounds of offline edits + concurrent TUI edits + shuffled syncs & retries
        for rnd in range(12):
            # 1. Each offline client queues 4-6 random ops
            for cl in clients:
                n_ops = rng.randint(4, 6)
                for _ in range(n_ops):
                    cl["op_seq"] += 1
                    op_id = f"{cl['id']}-r{rnd}-op{cl['op_seq']}"
                    ts = next_ts()
                    choice = rng.choice([
                        "create", "create_child", "rename", "notes", "tag_add",
                        "tag_rm", "field_score", "field_note", "sheet", "shift",
                        "bookmark", "trash_restore",
                    ])
                    target = rng.choice(cl["known_nodes"])

                    if choice == "create":
                        tid = cl["next_temp"]
                        cl["next_temp"] -= 1
                        cl["known_nodes"].append(tid)
                        cl["outbox"].append({
                            "op_id": op_id,
                            "type": "node.create",
                            "ts": ts,
                            "payload": {"temp_id": tid, "name": f"N-{cl['id']}-{rnd}-{cl['op_seq']}", "type_id": t_task},
                        })
                    elif choice == "create_child":
                        tid = cl["next_temp"]
                        cl["next_temp"] -= 1
                        cl["known_nodes"].append(tid)
                        cl["outbox"].append({
                            "op_id": op_id,
                            "type": "node.create",
                            "ts": ts,
                            "payload": {
                                "temp_id": tid,
                                "name": f"Ch-{rnd}-{cl['op_seq']}",
                                "parent_id": target,
                                "type_id": t_task,
                            },
                        })
                    elif choice == "rename":
                        cl["outbox"].append({
                            "op_id": op_id,
                            "type": "node.rename",
                            "ts": ts,
                            "payload": {"node_id": target, "name": f"Ren-{cl['id']}-{rnd}-{cl['op_seq']}"},
                        })
                    elif choice == "notes":
                        ref_target = rng.choice(cl["known_nodes"])
                        cl["outbox"].append({
                            "op_id": op_id,
                            "type": "node.set_notes",
                            "ts": ts,
                            "payload": {
                                "node_id": target,
                                "notes": f"Notes by {cl['id']} round {rnd} see [[#{ref_target}]]",
                            },
                        })
                    elif choice == "tag_add":
                        cl["outbox"].append({
                            "op_id": op_id,
                            "type": "node.set_tags",
                            "ts": ts,
                            "payload": {"node_id": target, "add": [rng.choice(["work", "urgent", "idea", "v2"])]},
                        })
                    elif choice == "tag_rm":
                        cl["outbox"].append({
                            "op_id": op_id,
                            "type": "node.set_tags",
                            "ts": ts,
                            "payload": {"node_id": target, "remove": [rng.choice(["work", "urgent"])]},
                        })
                    elif choice == "field_score":
                        cl["outbox"].append({
                            "op_id": op_id,
                            "type": "field_value.set",
                            "ts": ts,
                            "payload": {"node_id": target, "def_id": f_score, "value": str(rng.randint(1, 500))},
                        })
                    elif choice == "field_note":
                        cl["outbox"].append({
                            "op_id": op_id,
                            "type": "field_value.set",
                            "ts": ts,
                            "payload": {"node_id": target, "def_id": f_note, "value": f"sum-{cl['id']}-{rnd}"},
                        })
                    elif choice == "sheet":
                        sh = Sheet.empty().set_cell(0, 0, str(rng.randint(1, 99))).set_cell(0, 1, "=A1*3")
                        cl["outbox"].append({
                            "op_id": op_id,
                            "type": "sheet.update",
                            "ts": ts,
                            "payload": {"node_id": r1, "def_id": sh_did, "sheet_json": sh.dumps(), "label": "Fuzz sheet"},
                        })
                    elif choice == "shift":
                        cl["outbox"].append({
                            "op_id": op_id,
                            "type": "node.shift",
                            "ts": ts,
                            "payload": {"ids": [target], "delta": rng.choice([-1, 1])},
                        })
                    elif choice == "bookmark":
                        bid = cl["next_temp"]
                        cl["next_temp"] -= 1
                        cl["outbox"].append({
                            "op_id": op_id,
                            "type": "bookmark.add",
                            "ts": ts,
                            "payload": {"temp_id": bid, "node_id": target, "name": f"BM-{rnd}-{cl['op_seq']}"},
                        })
                    elif choice == "trash_restore":
                        if target not in (r1, r2):
                            cl["outbox"].append({
                                "op_id": op_id,
                                "type": "node.trash",
                                "ts": ts,
                                "payload": {"ids": [target]},
                            })

            # 2. Concurrent live TUI edits directly on SQLite
            tui_store.sync()
            tui_node = ops.create_node(tui_store, f"TUI-{rnd}", type_id=t_task)
            ops.set_notes(tui_store, r2, f"TUI notes round {rnd}")
            ops.set_field_value(tui_store, r2, f_score, rnd * 10 + 7)
            assert [i for i in check(tui_store) if i.kind != "broken_wikilink"] == []

            # 3. Clients reconnect in randomized order, occasionally re-sending duplicate ops!
            order = list(clients)
            rng.shuffle(order)
            for cl in order:
                srv_store.sync()
                batch = cl["outbox"]
                if batch:
                    res = S.apply_sync_ops(srv_store, cl["id"], batch)
                    # Simulate network retry: re-pushing the exact same batch MUST be 100% idempotent!
                    if rng.random() < 0.4:
                        res_dup = S.apply_sync_ops(srv_store, cl["id"], batch)
                        assert all(r.get("duplicate") is True for r in res_dup["results"] if r["status"] != "error")
                    # Remap client's known_nodes with returned id_map
                    nmap = res["id_map"].get("node", {})
                    cl["known_nodes"] = [
                        nmap.get(str(nid), nid) for nid in cl["known_nodes"]
                    ]
                    cl["known_nodes"].append(tui_node)
                    cl["outbox"] = []

                # Pull incremental delta and apply to client's local mirror
                delta = S.get_changes_since(srv_store, cl["seq"])
                if delta["full"]:
                    cl["tables"] = copy.deepcopy(delta["tables"])
                else:
                    cl["tables"] = _apply_changes_to_tables(cl["tables"], delta["changes"])
                cl["seq"] = delta["seq"]
                # Check strict SQLite structural integrity (ignore expected broken_wikilink info when a target is concurrently trashed)
                assert [i for i in check(srv_store) if i.kind != "broken_wikilink"] == []

        # Final sync pass for every client -> EVERY client must match full SQLite snapshot identically!
        srv_store.sync()
        tui_store.sync()
        assert [i for i in check(srv_store) if i.kind != "broken_wikilink"] == []
        assert [i for i in check(tui_store) if i.kind != "broken_wikilink"] == []

        authoritative = _canonical_tables(S.get_full_snapshot(srv_store)["tables"])
        for cl in clients:
            delta = S.get_changes_since(srv_store, cl["seq"])
            if delta["full"]:
                cl["tables"] = copy.deepcopy(delta["tables"])
            else:
                cl["tables"] = _apply_changes_to_tables(cl["tables"], delta["changes"])
            cl["seq"] = delta["seq"]
            assert _canonical_tables(cl["tables"]) == authoritative, f"{cl['id']} diverged!"
    finally:
        tui_store.close()
        srv_store.close()


def test_lww_field_level_convergence_is_order_independent(tmp_path):
    """Two databases applying the same concurrent offline batches in opposite order
    converge to the exact same node name, notes, and field values."""
    def run_order(first: str) -> dict[str, Any]:
        s = Store.open(tmp_path / f"lww_{first}.db")
        try:
            t = ops.create_type(s, "Item")
            f1 = ops.add_field_def(s, "type", t, "Price", Kind.INTEGER)
            f2 = ops.add_field_def(s, "type", t, "Owner", Kind.STRING)
            n = ops.create_node(s, "Orig", type_id=t)
            ops.set_notes(s, n, "Orig notes")

            batch_a = [
                {"op_id": "a1", "type": "node.rename", "ts": "2099-01-01T10:00:01.000000Z", "payload": {"node_id": n, "name": "Name-A"}},
                {"op_id": "a2", "type": "node.set_notes", "ts": "2099-01-01T10:00:05.000000Z", "payload": {"node_id": n, "notes": "Notes-A-Wins"}},
                {"op_id": "a3", "type": "field_value.set", "ts": "2099-01-01T10:00:02.000000Z", "payload": {"node_id": n, "def_id": f1, "value": "100"}},
            ]
            batch_b = [
                {"op_id": "b1", "type": "node.rename", "ts": "2099-01-01T10:00:04.000000Z", "payload": {"node_id": n, "name": "Name-B-Wins"}},
                {"op_id": "b2", "type": "node.set_notes", "ts": "2099-01-01T10:00:03.000000Z", "payload": {"node_id": n, "notes": "Notes-B-Loses"}},
                {"op_id": "b3", "type": "field_value.set", "ts": "2099-01-01T10:00:02.000000Z", "payload": {"node_id": n, "def_id": f2, "value": "Bob"}},
            ]
            if first == "a":
                S.apply_sync_ops(s, "client-a", batch_a)
                S.apply_sync_ops(s, "client-b", batch_b)
            else:
                S.apply_sync_ops(s, "client-b", batch_b)
                S.apply_sync_ops(s, "client-a", batch_a)
            assert check(s) == []
            row = s.get("node", n)
            vals = ops.node_values(s, n)
            return {
                "name": row["name"],
                "notes": row["notes"],
                "price": vals[f1],
                "owner": vals[f2],
            }
        finally:
            s.close()

    res_ab = run_order("a")
    res_ba = run_order("b")
    assert res_ab == res_ba == {
        "name": "Name-B-Wins",
        "notes": "Notes-A-Wins",
        "price": 100,
        "owner": "Bob",
    }
