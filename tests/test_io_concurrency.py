"""Concurrent-mutation & SQLite snapshot-isolation tests for JSON/JSONL I/O and sync.

Verifies that simultaneous TUI + web + CLI access on the same SQLite database
file never produces torn JSON exports, stale-index KeyErrors, NotFoundErrors on
deleted types/nodes, or corrupted state under concurrent imports/merges.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from treenode.core import fields as F
from treenode.core import ops, sync as S, typesys as T
from treenode.core.check import check
from treenode.core.store import Store
from treenode.io import export_text, import_text, json_io
from treenode.io.common import Snapshot
from treenode.web.app import create_app


BUILTIN_TYPE_NAMES = {"Node", "Task", "Note", "Contact", "Project", "Bookmark"}


def _seed_v1(store: Store) -> dict[str, int]:
    """Seed a rich database with a consistent generation=1 across all tables."""
    with store.action("seed v1"):
        t_item = ops.create_type(store, "Item", icon="*", color="green")
        f_gen = ops.add_field_def(store, "type", t_item, "gen", F.Kind.TEXT)
        t_ephem = ops.create_type(store, "Ephemeral", icon="!", color="red")

        root = ops.create_node(store, "Gen 1", type_id=t_item, notes="notes gen 1")
        ops.set_field_value(store, root, f_gen, "1")
        ops.add_manual_tags(store, [root], ["gen_1"])

        ephem = ops.create_node(store, "Will Be Deleted", parent_id=root, type_id=t_ephem)
        ops.set_bookmark(store, root, letter="a", name="Gen 1")
        ops.save_search(store, "Current Gen", "Gen 1")
        ops.save_voice_readout(store, "Voice Gen 1", "Gen 1", max_words=50)
    return {
        "t_item": t_item,
        "f_gen": f_gen,
        "t_ephem": t_ephem,
        "root": root,
        "ephem": ephem,
    }


def _apply_gen(store: Store, ids: dict[str, int], gen: int, *, delete_ephem: bool = False) -> None:
    """Atomically advance every table (node, field_value, node_tag, bookmark,
    saved_search, voice_readout, plus optional type/node deletion) to `gen`."""
    with store.action(f"advance to gen {gen}"):
        root = ids["root"]
        ops.rename_node(store, root, f"Gen {gen}")
        ops.set_notes(store, root, f"notes gen {gen}")
        ops.set_field_value(store, root, ids["f_gen"], str(gen))
        old_tags = [
            r["tag"]
            for r in store.read("SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual'", (root,))
        ]
        if old_tags:
            ops.remove_manual_tags(store, [root], old_tags)
        ops.add_manual_tags(store, [root], [f"gen_{gen}"])

        if delete_ephem and store.index.is_live(ids["ephem"]):
            ops.trash_nodes(store, [ids["ephem"]])
            ops.empty_trash(store)
            ops.delete_type(store, ids["t_ephem"])

        # Add a transient type + child on each gen
        extra_name = f"Extra_{gen}"
        t_extra = ops.create_type(store, extra_name, icon="+", color="cyan")
        ops.create_node(store, f"Child {gen}", parent_id=root, type_id=t_extra)

        ops.set_bookmark(store, root, letter="a", name=f"Gen {gen}")
        for ss in store.read("SELECT id FROM saved_search"):
            ops.delete_search(store, ss["id"])
        ops.save_search(store, f"Current Gen {gen}", f"Gen {gen}")
        for vr in store.read("SELECT id FROM voice_readout"):
            ops.delete_voice_readout(store, vr["id"])
        ops.save_voice_readout(store, f"Voice Gen {gen}", f"Gen {gen}", max_words=50 + gen)


def _assert_doc_consistent(doc: dict[str, Any], *, is_subtree: bool = False) -> int:
    """Assert zero cross-table tearing in an exported treenode JSON envelope.
    Returns the consistent generation number observed."""
    assert doc["format"] == "treenode"
    assert doc["version"] == 1
    type_names = BUILTIN_TYPE_NAMES | {t["name"] for t in doc["types"]}

    refs: set[int] = set()
    stack = list(doc["nodes"])
    while stack:
        n = stack.pop()
        assert n["type"] in type_names, f"node {n['name']!r} references missing type {n['type']!r}"
        refs.add(n["ref"])
        stack.extend(n.get("children", []))

    for bm in doc["bookmarks"]:
        assert bm["node"] in refs, f"bookmark {bm!r} points to non-exported ref"

    root = next(n for n in doc["nodes"] if n["name"].startswith("Gen "))
    gen = int(root["name"].split()[1])
    assert root["notes"] == f"notes gen {gen}"
    assert f"gen_{gen}" in root["tags"]
    gen_fields = [f for f in root["fields"] if f["name"] == "gen"]
    assert gen_fields and gen_fields[0]["value"] == str(gen)

    bm_a = next(b for b in doc["bookmarks"] if b["letter"] == "a")
    assert bm_a["name"] == f"Gen {gen}"

    if not is_subtree:
        assert len(doc["saved_searches"]) == 1
        assert doc["saved_searches"][0]["query"] == f"Gen {gen}"
        assert len(doc["voice_readouts"]) == 1
        assert doc["voice_readouts"][0]["name"] == f"Voice Gen {gen}"
    return gen


def test_export_snapshot_isolation_mid_export_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """If another connection commits a multi-table mutation (including node & type
    deletion) halfway through export(), the in-flight export must finish cleanly
    with the exact pre-mutation snapshot, and the next export must see the new state."""
    db_path = tmp_path / "iso.db"
    writer = Store.open(db_path)
    reader = Store.open(db_path)
    try:
        ids = _seed_v1(writer)
        reader.sync()
        expected_v1 = export_text(writer, "json")

        orig_export_node_dicts = json_io.export_node_dicts
        fired = False

        def hooked_export_node_dicts(store: Store, roots=None):
            nonlocal fired
            res = orig_export_node_dicts(store, roots)
            if store is reader and not fired:
                fired = True
                # Commit V2 (deleting Ephemeral node + type & advancing all tables)
                # right between reading nodes and reading types/bookmarks/searches!
                _apply_gen(writer, ids, 2, delete_ephem=True)
            return res

        monkeypatch.setattr(json_io, "export_node_dicts", hooked_export_node_dicts)

        got_v1 = export_text(reader, "json")
        assert fired is True
        assert got_v1 == expected_v1
        assert _assert_doc_consistent(json_io.loads_strict(got_v1)) == 1

        # Next export picks up V2 cleanly and matches writer byte-for-byte
        expected_v2 = export_text(writer, "json")
        got_v2 = export_text(reader, "json")
        assert got_v2 == expected_v2
        assert _assert_doc_consistent(json_io.loads_strict(got_v2)) == 2
    finally:
        reader.close()
        writer.close()


def test_export_stale_index_syncs_atomically_with_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Even when reader's in-memory index is stale (V1) while disk is at V2
    (with a purged node!), and writer commits V3 mid-export right after Snapshot
    starts, reader must atomically sync to V2 (no KeyError) and export exact V2."""
    db_path = tmp_path / "stale.db"
    writer = Store.open(db_path)
    reader = Store.open(db_path)
    try:
        ids = _seed_v1(writer)
        reader.sync()  # reader index has V1 (including ephem node!)

        # Writer advances to V2 and hard-purges ephem node + type.
        # Do NOT call reader.sync() — reader.index is now stale!
        _apply_gen(writer, ids, 2, delete_ephem=True)
        expected_v2 = export_text(writer, "json")

        orig_init = Snapshot.__init__
        fired = False

        def hooked_snapshot_init(self, store: Store):
            nonlocal fired
            orig_init(self, store)
            if store is reader and not fired:
                fired = True
                _apply_gen(writer, ids, 3)

        monkeypatch.setattr(Snapshot, "__init__", hooked_snapshot_init)

        got_v2 = export_text(reader, "json")
        assert fired is True
        assert got_v2 == expected_v2
        assert _assert_doc_consistent(json_io.loads_strict(got_v2)) == 2

        expected_v3 = export_text(writer, "json")
        got_v3 = export_text(reader, "json")
        assert got_v3 == expected_v3
        assert _assert_doc_consistent(json_io.loads_strict(got_v3)) == 3
    finally:
        reader.close()
        writer.close()


def test_sync_snapshot_and_changes_isolation_mid_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """get_full_snapshot() and get_changes_since() must observe one atomic SQLite
    snapshot even when another connection writes mid-read."""
    db_path = tmp_path / "sync_iso.db"
    writer = Store.open(db_path)
    reader = Store.open(db_path)
    try:
        ids = _seed_v1(writer)
        reader.sync()
        v1_seq = writer.sync_seq()

        # Hook Store.read on reader to trigger a writer commit right after the first table read
        orig_read = Store.read
        fired_full = False

        def hooked_read(self, sql: str, params=()):
            nonlocal fired_full
            rows = orig_read(self, sql, params)
            if self is reader and not fired_full and 'FROM "node"' in sql:
                fired_full = True
                _apply_gen(writer, ids, 2, delete_ephem=True)
            return rows

        monkeypatch.setattr(Store, "read", hooked_read)
        snap = S.get_full_snapshot(reader)
        assert fired_full is True
        assert snap["seq"] == v1_seq
        root_row = next(r for r in snap["tables"]["node"] if r["id"] == ids["root"])
        bm_row = next(r for r in snap["tables"]["bookmark"] if r["letter"] == "a")
        assert root_row["name"] == "Gen 1"
        assert bm_row["name"] == "Gen 1"

        # Now test get_changes_since(since=v1_seq) with writer advancing to V3 mid-read
        v2_seq = writer.sync_seq()
        fired_inc = False

        def hooked_read_inc(self, sql: str, params=()):
            nonlocal fired_inc
            rows = orig_read(self, sql, params)
            if self is reader and not fired_inc and "FROM sync_change" in sql:
                fired_inc = True
                _apply_gen(writer, ids, 3)
            return rows

        monkeypatch.setattr(Store, "read", hooked_read_inc)
        inc = S.get_changes_since(reader, v1_seq)
        assert fired_inc is True
        assert inc["full"] is False
        assert inc["seq"] == v2_seq
        assert all(c["seq"] <= inc["seq"] for c in inc["changes"])
    finally:
        reader.close()
        writer.close()


def test_readonly_store_export_under_concurrent_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A readonly Store connection must also get full WAL snapshot isolation."""
    db_path = tmp_path / "ro.db"
    writer = Store.open(db_path)
    try:
        ids = _seed_v1(writer)
        expected_v1 = export_text(writer, "json")

        ro = Store.open(db_path, readonly=True)
        try:
            orig_export_node_dicts = json_io.export_node_dicts
            fired = False

            def hooked(store: Store, roots=None):
                nonlocal fired
                res = orig_export_node_dicts(store, roots)
                if store is ro and not fired:
                    fired = True
                    _apply_gen(writer, ids, 2, delete_ephem=True)
                return res

            monkeypatch.setattr(json_io, "export_node_dicts", hooked)
            got_v1 = export_text(ro, "json")
            assert fired is True
            assert got_v1 == expected_v1

            got_v2 = export_text(ro, "json")
            assert got_v2 == export_text(writer, "json")
            fresh = Store.memory()
            import_text(fresh, "json", got_v2)
            assert check(fresh) == []
        finally:
            ro.close()
    finally:
        writer.close()


def test_export_inside_active_action_transaction(tmp_path: Path):
    """Calling export_text() inside store.action() must observe uncommitted writes
    without rolling back or disrupting the outer transaction."""
    store = Store.open(tmp_path / "in_tx.db")
    try:
        with store.action("create and export"):
            nid = ops.create_node(store, "In Flight Node", notes="uncommitted")
            text = export_text(store, "json")
            doc = json_io.loads_strict(text)
            assert [n["name"] for n in doc["nodes"]] == ["In Flight Node"]
            ops.add_manual_tags(store, [nid], ["after_export"])

        # Outer transaction must have committed both operations
        final_doc = json_io.loads_strict(export_text(store, "json"))
        assert [n["name"] for n in final_doc["nodes"]] == ["In Flight Node"]
        assert final_doc["nodes"][0]["tags"] == ["after_export"]
        assert check(store) == []
    finally:
        store.close()


def test_multithreaded_concurrent_writes_and_exports_zero_tearing(tmp_path: Path):
    """Stress multiple writer & reader threads on independent SQLite connections
    to the same .db file; every exported JSON/JSONL snapshot must be internally
    consistent with zero tearing and re-import cleanly."""
    db_path = tmp_path / "threads.db"
    init_store = Store.open(db_path)
    ids = _seed_v1(init_store)
    init_store.close()

    stop = threading.Event()
    errors: list[BaseException] = []
    stats = {"writes": 0, "exports": 0, "jsonl_exports": 0, "subtree_exports": 0}
    stats_lock = threading.Lock()
    gen_counter = 1
    gen_lock = threading.Lock()

    def writer_worker(worker_idx: int) -> None:
        nonlocal gen_counter
        s = Store.open(db_path)
        try:
            for _ in range(30):
                if stop.is_set() or errors:
                    break
                with gen_lock:
                    gen_counter += 1
                    g = gen_counter
                _apply_gen(s, ids, g, delete_ephem=(g == 2))
                # Periodically prune older extra children to keep tree bounded and test deletes
                if g % 5 == 0:
                    with s.action("prune old children"):
                        kids = list(s.index.children(ids["root"]))
                        if len(kids) > 4:
                            ops.trash_nodes(s, [kids[0]])
                            ops.empty_trash(s)
                with stats_lock:
                    stats["writes"] += 1
        except BaseException as e:
            errors.append(e)
            stop.set()
        finally:
            s.close()

    def reader_worker() -> None:
        s = Store.open(db_path, readonly=True)
        try:
            i = 0
            while not stop.is_set() and not errors:
                i += 1
                raw = export_text(s, "json")
                doc = json_io.loads_strict(raw)
                _assert_doc_consistent(doc, is_subtree=False)
                if i % 10 == 0:
                    fresh = Store.memory()
                    import_text(fresh, "json", raw)
                    assert check(fresh) == []

                jl = export_text(s, "jsonl")
                lines = [ln for ln in jl.splitlines() if ln.strip()]
                assert lines
                for ln in lines:
                    obj = json_io.loads_strict(ln)
                    assert isinstance(obj, dict) and "name" in obj

                sub = export_text(s, "json", [ids["root"]])
                sub_doc = json_io.loads_strict(sub)
                _assert_doc_consistent(sub_doc, is_subtree=True)

                with stats_lock:
                    stats["exports"] += 1
                    stats["jsonl_exports"] += 1
                    stats["subtree_exports"] += 1
        except BaseException as e:
            errors.append(e)
            stop.set()
        finally:
            s.close()

    writers = [threading.Thread(target=writer_worker, args=(i,)) for i in range(2)]
    readers = [threading.Thread(target=reader_worker) for _ in range(2)]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join(timeout=60)
    stop.set()
    for t in readers:
        t.join(timeout=30)

    assert errors == [], errors
    assert stats["writes"] == 60
    assert stats["exports"] >= 5

    verify = Store.open(db_path, readonly=True)
    try:
        assert check(verify) == []
    finally:
        verify.close()


def test_multiprocess_concurrent_tui_writer_and_web_export_import(tmp_path: Path):
    """Spawn a real external Python process continuously mutating the SQLite DB
    (simulating a live TUI) while treenode-web serves concurrent /api/export/json
    and /api/import/json requests."""
    import socket
    import uvicorn

    db_path = tmp_path / "mp.db"
    init_store = Store.open(db_path)
    ids = _seed_v1(init_store)
    init_store.close()

    # Subprocess script simulating a live TUI writing generations 2..81
    worker_code = """
import sys, time
from treenode.core import ops
from treenode.core.store import Store

db_path, root_id, f_gen = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
s = Store.open(db_path)
try:
    for gen in range(2, 82):
        with s.action(f"tui gen {gen}"):
            ops.rename_node(s, root_id, f"Gen {gen}")
            ops.set_notes(s, root_id, f"notes gen {gen}")
            ops.set_field_value(s, root_id, f_gen, str(gen))
            old_tags = [r["tag"] for r in s.read("SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual'", (root_id,))]
            if old_tags:
                ops.remove_manual_tags(s, [root_id], old_tags)
            ops.add_manual_tags(s, [root_id], [f"gen_{gen}"])
            ops.set_bookmark(s, root_id, letter="a", name=f"Gen {gen}")
            for ss in s.read("SELECT id FROM saved_search"):
                ops.delete_search(s, ss["id"])
            ops.save_search(s, f"Current Gen {gen}", f"Gen {gen}")
            for vr in s.read("SELECT id FROM voice_readout"):
                ops.delete_voice_readout(s, vr["id"])
            ops.save_voice_readout(s, f"Voice Gen {gen}", f"Gen {gen}", max_words=50 + gen)
        time.sleep(0.002)
finally:
    s.close()
"""

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    web_store = Store.open(db_path)
    app = create_app(web_store)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10
    while not srv.started and time.monotonic() < deadline:
        time.sleep(0.02)

    proc = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(db_path), str(ids["root"]), str(ids["f_gen"])],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    exports_ok = 0
    imports_ok = 0
    try:
        while proc.poll() is None or exports_ok < 10:
            with urllib.request.urlopen(f"{base}/api/export/json", timeout=10) as resp:
                assert resp.status == 200
                body = resp.read().decode("utf-8")
            doc = json_io.loads_strict(body)
            _assert_doc_consistent(doc)
            exports_ok += 1

            if exports_ok % 4 == 0:
                payload = json.dumps({
                    "text": json.dumps({"name": f"Web Imported {exports_ok}"}),
                }).encode("utf-8")
                req = urllib.request.Request(
                    f"{base}/api/import/json",
                    data=payload,
                    headers={
                        "Content-Type": "application/json",
                        "X-Requested-With": "treenode",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    assert resp.status == 200
                    res = json.loads(resp.read().decode("utf-8"))
                    assert res["ok"] is True
                imports_ok += 1

            if proc.poll() is not None and exports_ok >= 10:
                break

        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, f"TUI writer failed: {err}\n{out}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        srv.should_exit = True
        th.join(timeout=5)
        web_store.close()

    assert exports_ok >= 10
    assert imports_ok >= 2

    final = Store.open(db_path, readonly=True)
    try:
        assert check(final) == []
        final_doc = json_io.loads_strict(export_text(final, "json"))
        assert _assert_doc_consistent(final_doc) == 81
        # Verify final web-exported JSON imports cleanly into fresh DB
        fresh = Store.memory()
        import_text(fresh, "json", export_text(final, "json"))
        assert check(fresh) == []
    finally:
        final.close()


def test_concurrent_json_imports_and_merges_two_connections(tmp_path: Path):
    """Two independent connections concurrently importing and merging JSON
    documents must serialize cleanly via SQLite WAL + BEGIN IMMEDIATE with zero
    corruption and all items preserved."""
    db_path = tmp_path / "merge_conc.db"
    init = Store.open(db_path)
    with init.action("setup"):
        t_prod = ops.create_type(init, "Product")
        ops.add_field_def(init, "type", t_prod, "sku", F.Kind.TEXT)
        ops.add_field_def(init, "type", t_prod, "qty", F.Kind.INTEGER)
    init.close()

    errors: list[BaseException] = []

    def worker(worker_id: int) -> None:
        s = Store.open(db_path)
        try:
            for i in range(15):
                # Unique node insert
                doc_new = json.dumps({
                    "name": f"W{worker_id}-Item-{i}",
                    "type": "Product",
                    "fields": {"sku": f"W{worker_id}-{i}", "qty": str(i)},
                })
                import_text(s, "json", doc_new)

                # Shared merge target by sku
                doc_merge = json.dumps({
                    "name": f"Shared-{i % 5}",
                    "type": "Product",
                    "fields": {"sku": f"SHARED-{i % 5}", "qty": str(worker_id * 100 + i)},
                })
                import_text(s, "json", doc_merge, merge=True, merge_key="sku")
        except BaseException as e:
            errors.append(e)
        finally:
            s.close()

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert errors == [], errors

    verify = Store.open(db_path, readonly=True)
    try:
        assert check(verify) == []
        names = {verify.index.get(nid).name for nid in verify.index.roots()}
        # 2 * 15 = 30 unique items + 5 deduplicated shared merge targets = 35 roots
        assert len(names) == 35
        for w in range(2):
            for i in range(15):
                assert f"W{w}-Item-{i}" in names
        for k in range(5):
            assert f"Shared-{k}" in names
    finally:
        verify.close()


@pytest.mark.parametrize("readonly", [True, False])
def test_open_does_not_miss_commit_during_index_build(tmp_path, monkeypatch, readonly):
    from treenode.core.index import NodeIndex

    path = tmp_path / "open.db"
    writer = Store.open(path)
    try:
        nid = ops.create_node(writer, "Before")
        rebuild = NodeIndex.rebuild
        fired = False

        def commit_after_read(index):
            nonlocal fired
            rebuild(index)
            if not fired:
                fired = True
                ops.rename_node(writer, nid, "After")

        monkeypatch.setattr(NodeIndex, "rebuild", commit_after_read)
        reader = Store.open(path, readonly=readonly)
        try:
            assert fired
            reader.sync()
            assert reader.index.get(nid).name == reader.get("node", nid)["name"] == "After"
        finally:
            reader.close()
    finally:
        writer.close()
