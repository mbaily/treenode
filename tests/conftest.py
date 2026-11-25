import pytest

from treenode.core.store import Store

DATA_TABLES = ("type", "type_default_tag", "node", "node_tag", "field_def", "field_value",
               "bookmark", "saved_search")


@pytest.fixture
def store():
    s = Store.memory()
    yield s
    s.close()


def dump(store: Store) -> dict:
    """Snapshot of all data tables (not the undo log) for round-trip checks."""
    out = {}
    for t in DATA_TABLES:
        out[t] = sorted((tuple(sorted(r.items())) for r in store.read(f"SELECT * FROM {t}")), key=repr)
    return out


def index_snapshot(store: Store) -> dict:
    idx = store.index
    return {i: (e.parent_id, e.position, e.name, e.type_id, e.deleted_at)
            for i, e in idx.entries.items()}


def assert_undo_roundtrip(store: Store, fn) -> object:
    """Run fn(); undo must restore DB+index exactly; redo must reproduce the result."""
    before, before_idx = dump(store), index_snapshot(store)
    result = fn()
    after, after_idx = dump(store), index_snapshot(store)
    assert store.undo() is not None
    assert dump(store) == before
    assert index_snapshot(store) == before_idx
    assert store.redo() is not None
    assert dump(store) == after
    assert index_snapshot(store) == after_idx
    return result
