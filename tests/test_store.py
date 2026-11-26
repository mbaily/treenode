import pytest

from treenode.core import ops
from treenode.core.store import Store
from treenode.db.connection import backup
from treenode.errors import ReadOnlyError, SchemaError, ValidationError


def test_new_file_and_persistent_undo(tmp_path):
    p = tmp_path / "t.db"
    s = Store.open(p)
    a = ops.create_node(s, "A")
    ops.rename_node(s, a, "B")
    s.close()

    s = Store.open(p)
    assert s.index.get(a).name == "B"
    assert s.undo() == "Rename to 'B'"
    assert s.index.get(a).name == "A"
    s.close()

    s = Store.open(p)  # redo survives restart too
    assert s.redo() == "Rename to 'B'"
    assert s.index.get(a).name == "B"
    s.close()


def test_readonly(tmp_path):
    p = tmp_path / "t.db"
    s = Store.open(p)
    ops.create_node(s, "A")
    s.close()
    r = Store.open(p, readonly=True)
    assert [r.index.get(i).name for i in r.index.roots()] == ["A"]
    with pytest.raises(ReadOnlyError):
        ops.create_node(r, "B")
    with pytest.raises(ReadOnlyError):
        r.undo()
    r.close()


def test_readonly_requires_existing_db(tmp_path):
    p = tmp_path / "empty.db"
    p.touch()
    with pytest.raises(SchemaError):
        Store.open(p, readonly=True)


def test_redo_branch_discarded(store):
    a = ops.create_node(store, "A")
    ops.rename_node(store, a, "B")
    store.undo()
    assert store.can_redo()
    ops.rename_node(store, a, "C")
    assert not store.can_redo()
    assert [g["label"] for g in store.undo_history()] == ["Create 'A'", "Rename to 'C'"]


def test_undo_depth_pruned():
    s = Store.memory(undo_depth=3)
    for i in range(5):
        ops.create_node(s, f"n{i}")
    assert len(s.undo_history()) == 3
    for _ in range(3):
        assert s.undo()
    assert s.undo() is None
    assert len(s.index.roots()) == 2


def test_failed_action_rolls_back(store):
    a = ops.create_node(store, "A")
    with pytest.raises(ValidationError):
        with store.action("bad") as tx:
            tx.update("node", a, {"name": "changed"})
            raise ValidationError("boom")
    assert store.index.get(a).name == "A"
    assert store.get("node", a)["name"] == "A"
    assert [g["label"] for g in store.undo_history()] == ["Create 'A'"]


def test_clear_undo(store):
    ops.create_node(store, "A")
    store.clear_undo()
    assert not store.can_undo()


def test_fold_state_not_undoable(store):
    a = ops.create_node(store, "A")
    ops.set_expanded(store, a, True)
    assert store.get("node", a)["expanded"] == 1
    assert [g["label"] for g in store.undo_history()] == ["Create 'A'"]


def test_backup_keeps_n(tmp_path):
    p = tmp_path / "t.db"
    Store.open(p).close()
    import time
    made = []
    for _ in range(3):
        made.append(backup(p, keep=2))
        time.sleep(1.05)
    left = sorted(tmp_path.glob("t.db.bak-*"))
    assert left == made[1:]


def test_foreign_sqlite_database_refused(tmp_path):
    import sqlite3
    p = tmp_path / "other.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE stuff(x)")
    c.commit()
    c.close()
    with pytest.raises(SchemaError, match="not a treenode database"):
        Store.open(p)
    tables = [r[0] for r in sqlite3.connect(p).execute("SELECT name FROM sqlite_master")]
    assert tables == ["stuff"]


def test_two_stores_share_a_file(tmp_path):
    p = tmp_path / "t.db"
    a = Store.open(p, session="a")
    b = Store.open(p, session="b")
    ops.create_node(a, "A")
    assert b.sync() and [b.index.get(i).name for i in b.index.roots()] == ["A"]
    assert not b.sync()
    r = Store.open(p, readonly=True)   # readers alongside writers are fine
    assert len(r.index.roots()) == 1
    with pytest.raises(ReadOnlyError):
        r.undo_to(1)
    a.close(); b.close(); r.close()


def test_noop_writes_do_not_create_undo_or_wipe_redo(store):
    from treenode.core.fields import Kind
    from treenode.core.sheet import Sheet
    from treenode.core.tagops import rename_tag

    n = ops.create_node(store, "N #tag")
    s_did = ops.add_field_def(store, "node", n, "Note", Kind.STRING)
    sh_did = ops.add_field_def(store, "node", n, "Sheet", Kind.SPREADSHEET)
    ops.set_field_value(store, n, s_did, "hello")
    ops.update_sheet(store, n, sh_did, Sheet.empty().set_cell(0, 0, "10"), label="Set A1")
    ops.rename_node(store, n, "N2 #tag")
    assert store.undo() == "Rename to 'N2 #tag'"
    assert store.can_redo()
    hist_before = store.undo_history()

    # No-op set_field_value, no-op update_sheet, no-op rename_tag must NOT add undo or clear redo
    ops.set_field_value(store, n, s_did, "hello")
    ops.update_sheet(store, n, sh_did, Sheet.empty().set_cell(0, 0, "10"), label="No-op")
    assert rename_tag(store, "tag", "tag") == 0
    assert store.undo_history() == hist_before
    assert store.can_redo()

    # Empty sheet on unset spreadsheet field must also be a no-op
    sh2_did = ops.add_field_def(store, "node", n, "Sheet2", Kind.SPREADSHEET)
    ops.rename_node(store, n, "N3 #tag")
    store.undo()
    hist2 = store.undo_history()
    ops.update_sheet(store, n, sh2_did, Sheet.empty(), label="Empty noop")
    assert store.undo_history() == hist2
    assert store.can_redo()


def test_concurrent_undo_blocks_duplicate_field_names_and_broken_links(tmp_path):
    from treenode.core.check import check
    from treenode.core.fields import Kind
    from treenode.core.store import ConflictError

    p = tmp_path / "c.db"
    a = Store.open(p, session="a")
    b = Store.open(p, session="b")
    try:
        n1 = ops.create_node(a, "N1")
        n2 = ops.create_node(a, "N2")
        n3 = ops.create_node(a, "N3")
        d1 = ops.add_field_def(a, "node", n1, "Sheet", Kind.SPREADSHEET)
        ops.move_field_to_node(a, n1, d1, n2)
        b.sync()
        # Session B creates a same-named field on N1 -> A's undo must conflict, not duplicate!
        ops.add_field_def(b, "node", n1, "Sheet", Kind.STRING)
        with pytest.raises(ConflictError):
            a.undo()
        assert check(a) == []
        assert len([d for d in ops.node_fields(a, n1) if d.name == "Sheet"]) == 1

        # Undo B's add -> now A's undo succeeds cleanly!
        assert b.undo()
        assert a.undo() == "Move field"
        assert check(a) == []

        # Concurrent broken node_link via update + purge
        ld = ops.add_field_def(a, "node", n1, "Ref", Kind.NODE_LINK)
        ops.set_field_value(a, n1, ld, n2)
        ops.set_field_value(a, n1, ld, n3)
        b.sync()
        ops.trash_nodes(b, [n2])
        ops.purge_nodes(b, [n2])
        with pytest.raises(ConflictError):
            a.undo()
        assert check(a) == []
        assert ops.node_values(a, n1)[ld] == n3
    finally:
        a.close()
        b.close()
