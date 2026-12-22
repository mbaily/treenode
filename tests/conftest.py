import os

import pytest

from treenode.core.store import Store

DATA_TABLES = ("type", "type_default_tag", "node", "node_tag", "field_def", "field_value",
               "bookmark", "saved_search")


@pytest.fixture(autouse=True)
def _replay_fixed_future_timestamps(monkeypatch):
    """Tests order sync ops with fixed timestamps in the 2030s. The server
    clamps far-future op timestamps to its own clock (S32); allow them here."""
    from treenode.core import sync
    from treenode.db import schema

    monkeypatch.setattr(sync, "LWW_CLOCK_AHEAD", None)
    # A replica that pulls such a stamp moves this process's clock (S48).
    monkeypatch.setattr(schema, "_LAST_TS", None)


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


def fuzz_seeds(default) -> list[int]:
    """Seeds for a randomized test: `default` normally; a fuzz campaign sets
    TREENODE_FUZZ_SEEDS ("N" = seeds 0..N-1, or "A-B" inclusive) and optionally
    TREENODE_FUZZ_SHARD ("i/n", every n-th seed starting at i) to split the
    seeds across parallel pytest processes (see tools/fuzz_campaign.py)."""
    spec = os.environ.get("TREENODE_FUZZ_SEEDS", "").strip()
    if not spec:
        seeds = list(default)
    elif "-" in spec:
        a, b = spec.split("-", 1)
        seeds = list(range(int(a), int(b) + 1))
    else:
        seeds = list(range(int(spec)))
    shard = os.environ.get("TREENODE_FUZZ_SHARD", "").strip()
    if shard:
        i, n = (int(x) for x in shard.split("/"))
        seeds = seeds[i::n]
    return seeds
