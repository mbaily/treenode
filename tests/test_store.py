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


def test_second_instance_refused(tmp_path):
    from treenode.db.connection import LockedError
    p = tmp_path / "t.db"
    a = Store.open(p)
    ops.create_node(a, "A")
    with pytest.raises(LockedError):
        Store.open(p)
    with pytest.raises(LockedError):
        Store.open(p, readonly=True)
    a.close()
    b = Store.open(p)            # free again after close
    assert [b.index.get(i).name for i in b.index.roots()] == ["A"]
    b.close()
    r1 = Store.open(p, readonly=True)
    r2 = Store.open(p, readonly=True)  # several readers are fine
    r1.close()
    r2.close()
