"""SQLite backup fuzzer, full-table fidelity, fault-injection & concurrent WAL stress tests.

Each fuzz seed builds a rich random database (all 13 field kinds, multi-level
types + overrides, ad-hoc fields, spreadsheets, trashed nodes, bookmarks, saved
searches, voice readouts, versioning snapshots, undo history, and event_log
entries), writes it to a real WAL SQLite file with live uncheckpointed writes,
and verifies `treenode.db.connection.backup()` preserves EVERY SQLite table
row-for-row with clean integrity checks, rotation, and zero leaked temp files.
"""

from __future__ import annotations

import os
import random
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import fuzz_seeds
from starlette.testclient import TestClient
from test_fuzz_json_export import build_rich_db

from treenode.core import fields as F, ops, versioning as V
from treenode.core.check import check
from treenode.core.store import Store
from treenode.db.connection import _list_backups, backup
from treenode.io import export_text
from treenode.web.app import create_app


def _dump_all_tables(conn: sqlite3.Connection) -> dict[str, list[tuple[Any, ...]]]:
    """Return sorted row tuples for every user SQLite table in `conn`."""
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    out: dict[str, list[tuple[Any, ...]]] = {}
    for t in tables:
        rows = [tuple(r) for r in conn.execute(f'SELECT * FROM "{t}"')]
        rows.sort(key=lambda row: tuple("" if v is None else f"{type(v).__name__}:{v}" for v in row))
        out[t] = rows
    return out


def _verify_backup_file(
    bak: Path,
    expected_tables: dict[str, list[tuple[Any, ...]]] | None = None,
    *,
    expected_issues: list[Any] | None = None,
) -> None:
    """Assert `bak` is a self-contained, intact SQLite DB with zero structural issues."""
    assert bak.exists() and bak.is_file()
    for sidecar in ("-journal", "-wal", "-shm"):
        assert not Path(f"{bak}{sidecar}").exists(), f"stray sidecar {bak}{sidecar}"

    raw = sqlite3.connect(str(bak))
    try:
        assert raw.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert raw.execute("PRAGMA foreign_key_check").fetchall() == []
        if expected_tables is not None:
            assert _dump_all_tables(raw) == expected_tables
    finally:
        raw.close()

    st = Store.open(bak, readonly=True)
    try:
        issues = check(st)
        assert [i for i in issues if i.repairable] == []
        if expected_issues is not None:
            assert issues == expected_issues
        else:
            assert issues == []
    finally:
        st.close()


@pytest.mark.parametrize("seed", fuzz_seeds(range(25)))
def test_fuzz_sqlite_backup_full_fidelity(seed: int, tmp_path: Path):
    """Fuzz full-fidelity SQLite backup across randomized rich DBs including
    event_log, undo history, trash, versioning snapshots, and live WAL frames."""
    rnd = random.Random(seed ^ 0xBACC0D3)
    mem = build_rich_db(rnd)

    # Save rich memory DB onto disk and reopen in WAL mode
    db_path = tmp_path / f"seed_{seed}.db"
    disk = Store.open(db_path)
    mem.conn.backup(disk.conn)
    disk.close()
    mem.close()

    store = Store.open(db_path)
    try:
        live = [nid for nid in store.index.entries if store.index.is_live(nid)]
        # Add live WAL mutations: versioning snapshots, branches, event_log entries, undo ops
        if live:
            pick = rnd.choice(live)
            V.create_node_snapshot(store, pick, label=f"snap-{seed}")
            if rnd.random() < 0.4:
                V.create_branch(store, pick, f"br-{seed}")
            ops.rename_node(store, pick, store.index.get(pick).name + " [wal]")
            if rnd.random() < 0.5:
                store.undo()
                store.redo()
        if rnd.random() < 0.5:
            V.create_db_snapshot(store, f"db-snap-{seed}")
        ops.create_node(store, f"WAL Uncheckpointed {seed}", notes="in wal")

        # Keep rotation size 1..4; do 1..3 rapid same-second backups with edits between
        keep = rnd.randint(1, 4)
        rounds = rnd.randint(1, 3)
        made: list[Path] = []
        mode = rnd.choice(["conn", "none", "readonly"])

        for r in range(rounds):
            if r > 0:
                ops.create_node(store, f"Round {r} seed {seed}")
            if mode == "conn":
                dest = backup(db_path, keep=keep, conn=store.conn)
            elif mode == "none":
                dest = backup(db_path, keep=keep, conn=None)
            else:
                ro = Store.open(db_path, readonly=True)
                try:
                    dest = backup(db_path, keep=keep, conn=ro.conn)
                finally:
                    ro.close()
            assert dest is not None
            made.append(dest)

        # No duplicate filenames across rapid same-second backups
        assert len(set(made)) == len(made)
        # No leaked .tmp files
        tmps = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
        assert tmps == [], f"leaked tmp files: {tmps}"

        # Exact keep rotation & chronological order
        remaining = _list_backups(db_path)
        assert remaining == made[-keep:]

        # Latest backup matches live DB row-for-row across EVERY table (incl. event_log!)
        expected_tables = _dump_all_tables(store.conn)
        expected_json = export_text(store, "json")
        expected_issues = check(store)
        assert [i for i in expected_issues if i.repairable] == []
        latest = remaining[-1]
        _verify_backup_file(latest, expected_tables, expected_issues=expected_issues)

        # Verify restored writable copy has identical JSON export and supports mutations/undo
        restored_path = tmp_path / f"restored_{seed}.db"
        shutil.copy2(latest, restored_path)
        restored = Store.open(restored_path)
        try:
            assert export_text(restored, "json") == expected_json
            assert restored.read("SELECT COUNT(*) AS c FROM event_log")[0]["c"] >= 1
            nid = ops.create_node(restored, "Post-Restore Edit")
            assert restored.index.is_live(nid)
            assert restored.undo() is not None
            assert not restored.index.is_live(nid)
            assert check(restored) == expected_issues
        finally:
            restored.close()

        # On 1 in 10 seeds, also exercise Web POST /api/backup
        if seed % 10 == 0:
            app = create_app(store)
            client = TestClient(app)
            resp = client.post(
                "/api/backup",
                json={},
                headers={"X-Requested-With": "treenode"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["ok"] is True
            web_bak = db_path.parent / data["filename"]
            _verify_backup_file(web_bak, expected_tables, expected_issues=expected_issues)
    finally:
        store.close()


def test_backup_same_second_collision_and_keep_rotation(tmp_path: Path):
    """Rapid back-to-back backups within the same second must never overwrite
    each other, must sort chronologically, and must keep exactly the newest `keep`."""
    db_path = tmp_path / "rapid.db"
    s = Store.open(db_path)
    try:
        made: list[Path] = []
        for i in range(12):
            ops.create_node(s, f"Item {i}")
            dest = backup(db_path, keep=4, conn=s.conn)
            assert dest is not None
            made.append(dest)

        assert len(set(made)) == 12
        remaining = _list_backups(db_path)
        assert remaining == made[-4:]

        # Each kept backup has its own exact count of nodes (9, 10, 11, 12)
        counts = []
        for bak in remaining:
            _verify_backup_file(bak)
            st = Store.open(bak, readonly=True)
            try:
                counts.append(len(st.index.roots()))
            finally:
                st.close()
        assert counts == [9, 10, 11, 12]
    finally:
        s.close()


def test_backup_glob_metacharacters_in_db_name(tmp_path: Path):
    """DB filenames containing `[`, `]`, or `?` must back up and prune properly
    without tripping over `Path.glob()` character-class syntax."""
    db_path = tmp_path / "notes[2026]?.db"
    unrelated = tmp_path / "notes2.db.bak-20260101-000000"
    unrelated.write_text("do not touch", encoding="utf-8")

    s = Store.open(db_path)
    try:
        made: list[Path] = []
        for i in range(5):
            ops.create_node(s, f"N{i}")
            dest = backup(db_path, keep=2, conn=s.conn)
            assert dest is not None
            made.append(dest)

        remaining = _list_backups(db_path)
        assert remaining == made[-2:]
        for bak in remaining:
            _verify_backup_file(bak)
        assert unrelated.read_text(encoding="utf-8") == "do not touch"
    finally:
        s.close()


def test_backup_failure_preserves_existing_backups_and_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Mid-backup errors or read-only directories must leave prior good backups
    untouched and clean up any temporary files."""
    db_path = tmp_path / "safe.db"
    s = Store.open(db_path)
    try:
        ops.create_node(s, "Good Data")
        good = backup(db_path, keep=5, conn=s.conn)
        assert good is not None
        good_bytes = good.read_bytes()

        # Simulate sqlite3.Connection.backup raising midway
        class BrokenConn:
            def backup(self, dst, **kwargs):
                dst.execute("CREATE TABLE junk(x INT)")
                raise sqlite3.OperationalError("simulated disk full")

        with pytest.raises(sqlite3.OperationalError, match="simulated disk full"):
            backup(db_path, keep=5, conn=BrokenConn())  # type: ignore[arg-type]

        # Prior good backup is untouched and zero .tmp files remain
        assert good.exists() and good.read_bytes() == good_bytes
        assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []
        _verify_backup_file(good)

        # Read-only directory also fails cleanly without touching `good`
        if os.geteuid() != 0:
            tmp_path.chmod(stat.S_IRUSR | stat.S_IXUSR)
            try:
                with pytest.raises(PermissionError):
                    backup(db_path, keep=5, conn=s.conn)
            finally:
                tmp_path.chmod(stat.S_IRWXU)
            assert good.exists() and good.read_bytes() == good_bytes
    finally:
        s.close()


def test_backup_concurrent_wal_multiprocess_zero_tearing(tmp_path: Path):
    """Run an external Python process continuously mutating a WAL SQLite DB
    across node, field_value, node_tag, bookmark, saved_search, voice_readout,
    and event_log while taking rapid backups — every backup must be intact and
    internally consistent with zero cross-table tearing."""
    db_path = tmp_path / "conc_bak.db"
    init = Store.open(db_path)
    with init.action("seed gen 1"):
        t_item = ops.create_type(init, "Item")
        f_gen = ops.add_field_def(init, "type", t_item, "gen", F.Kind.TEXT)
        root = ops.create_node(init, "Gen 1", type_id=t_item, notes="notes 1")
        ops.set_field_value(init, root, f_gen, "1")
        ops.add_manual_tags(init, [root], ["gen_1"])
        ops.set_bookmark(init, root, letter="a", name="Gen 1")
        ops.save_search(init, "Cur", "Gen 1")
        ops.save_voice_readout(init, "Voice Gen 1", "Gen 1", max_words=20)
    init.close()

    worker_code = """
import sys, time
from treenode.core import ops
from treenode.core.store import Store

db_path, root_id, f_gen = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
s = Store.open(db_path)
try:
    for gen in range(2, 62):
        with s.action(f"gen {gen}"):
            ops.rename_node(s, root_id, f"Gen {gen}")
            ops.set_notes(s, root_id, f"notes {gen}")
            ops.set_field_value(s, root_id, f_gen, str(gen))
            old_tags = [
                r["tag"]
                for r in s.read("SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual'", (root_id,))
            ]
            if old_tags:
                ops.remove_manual_tags(s, [root_id], old_tags)
            ops.add_manual_tags(s, [root_id], [f"gen_{gen}"])
            ops.set_bookmark(s, root_id, letter="a", name=f"Gen {gen}")
            for ss in s.read("SELECT id FROM saved_search"):
                ops.delete_search(s, ss["id"])
            ops.save_search(s, f"Cur {gen}", f"Gen {gen}")
            for vr in s.read("SELECT id FROM voice_readout"):
                ops.delete_voice_readout(s, vr["id"])
            ops.save_voice_readout(s, f"Voice Gen {gen}", f"Gen {gen}", max_words=20 + gen)
            extra = ops.create_node(s, f"Transient {gen}", parent_id=root_id)
            if gen % 3 == 0:
                ops.trash_nodes(s, [extra])
                ops.empty_trash(s)
        time.sleep(0.002)
finally:
    s.close()
"""

    proc = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(db_path), str(root), str(f_gen)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    baks: list[Path] = []
    live_conn = Store.open(db_path)
    try:
        i = 0
        while proc.poll() is None or len(baks) < 12:
            i += 1
            dest = backup(db_path, keep=50, conn=(live_conn.conn if i % 2 == 0 else None))
            assert dest is not None
            baks.append(dest)
            if proc.poll() is not None and len(baks) >= 12:
                break
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, f"writer failed: {err}\n{out}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        live_conn.close()

    assert len(baks) >= 12
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []

    # Every remaining backup captured mid-write must be intact & cross-table consistent
    remaining = _list_backups(db_path)
    assert len(remaining) >= 12
    observed_gens: list[int] = []
    for bak in remaining:
        _verify_backup_file(bak)
        st = Store.open(bak, readonly=True)
        try:
            name = st.index.get(root).name
            gen = int(name.split()[1])
            observed_gens.append(gen)
            assert st.get("node", root)["notes"] == f"notes {gen}"
            tags = [
                r["tag"]
                for r in st.read("SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual'", (root,))
            ]
            assert tags == [f"gen_{gen}"]
            assert st.read_one("SELECT name FROM bookmark WHERE letter = 'a'")["name"] == f"Gen {gen}"
            assert st.read_one("SELECT query FROM saved_search")["query"] == f"Gen {gen}"
            assert st.read_one("SELECT name FROM voice_readout")["name"] == f"Voice Gen {gen}"
            # Latest event_log entry matches the exact same generation!
            last_ev = st.read_one("SELECT label FROM event_log ORDER BY id DESC LIMIT 1")
            assert last_ev is not None
            assert last_ev["label"] in (f"gen {gen}", "seed gen 1")
        finally:
            st.close()

    # Generations observed across backups must be monotonically non-decreasing
    assert observed_gens == sorted(observed_gens)
