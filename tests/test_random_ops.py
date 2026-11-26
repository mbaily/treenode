"""Randomised operation sequences: integrity, index sync and full undo/redo."""

import random

import pytest

from conftest import dump, index_snapshot
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.check import check
from treenode.core.fields import Kind
from treenode.core.index import NodeIndex
from treenode.core.store import Store
from treenode.core.tagops import rename_tag
from treenode.errors import TreenodeError

WORDS = ["alpha", "beta #x", "gamma #y/z", "delta", "#q eps", "zeta"]
VALUES = {Kind.STRING: ["s #v", "plain"], Kind.INTEGER: ["1", "-5", "x"], Kind.FLOAT: ["2.5"],
          Kind.CURRENCY: ["3 USD", "4"], Kind.DATE: ["2026-01-01"], Kind.BOOLEAN: ["yes"],
          Kind.TEXT: ["multi\nline #t"],
          Kind.SPREADSHEET: ["{}", '{"v":1,"cells":{"A1":"10","A2":"=A1*2"}}', "not-json"]}


def live(store):
    return list(store.index.walk())


def step(store: Store, rnd: random.Random) -> None:
    nodes = live(store)
    trash = [r["id"] for r in ops.trash_items(store)]
    types = [t.id for t in T.all_types(store)]
    pick = lambda xs: rnd.choice(xs) if xs else None  # noqa: E731
    some = lambda xs: rnd.sample(xs, min(len(xs), rnd.randint(1, 4))) if xs else []  # noqa: E731
    op = rnd.choice([
        "create", "create", "create", "rename", "move", "trash", "restore", "purge", "clone",
        "shift", "indent", "outdent", "sort", "tag", "untag", "field", "value", "type",
        "newtype", "movetype", "deltype", "typefield", "promote", "renametag", "notes",
    ])
    match op:
        case "create":
            ops.create_node(store, rnd.choice(WORDS), pick(nodes + [None]),
                            rnd.choice([None, 0, 1]), type_id=rnd.choice(types))
        case "rename" if nodes:
            ops.rename_node(store, pick(nodes), rnd.choice(WORDS))
        case "notes" if nodes:
            ops.set_notes(store, pick(nodes), rnd.choice(["", "n #note", "x"]))
        case "move" if nodes:
            ops.move_nodes(store, some(nodes), pick(nodes + [None]), rnd.choice([None, 0, 2]))
        case "trash" if nodes:
            ops.trash_nodes(store, some(nodes))
        case "restore" if trash:
            ops.restore_nodes(store, some(trash))
        case "purge" if trash:
            ops.purge_nodes(store, some(trash))
        case "clone" if nodes:
            ops.clone_nodes(store, some(nodes), pick(nodes + [None]), deep=rnd.random() < 0.7)
        case "shift" if nodes:
            ops.shift_nodes(store, some(nodes), rnd.choice([-1, 1]))
        case "indent" if nodes:
            ops.indent_nodes(store, some(nodes))
        case "outdent" if nodes:
            ops.outdent_nodes(store, some(nodes))
        case "sort":
            ops.sort_children(store, pick(nodes + [None]), rnd.choice(["name", "type", "n"]),
                              rnd.random() < 0.5)
        case "tag" if nodes:
            ops.add_manual_tags(store, some(nodes), [rnd.choice(["a", "b/c", "x"])])
        case "untag" if nodes:
            ops.remove_manual_tags(store, some(nodes), [rnd.choice(["a", "b/c", "x"])])
        case "field" if nodes:
            ops.add_field_def(store, "node", pick(nodes), rnd.choice(["n", "m", "k"]),
                              rnd.choice(list(VALUES)))
        case "value" if nodes:
            nid = pick(nodes)
            defs = ops.node_fields(store, nid)
            if defs:
                d = rnd.choice(defs)
                ops.set_field_value(store, nid, d.id, rnd.choice(VALUES.get(d.kind, ["1"])))
        case "type" if nodes:
            ops.change_node_type(store, some(nodes), rnd.choice(types))
        case "newtype":
            ops.create_type(store, f"T{rnd.randint(0, 30)}", rnd.choice(types))
        case "movetype" if len(types) > 1:
            ops.move_type(store, rnd.choice(types[1:]), rnd.choice(types))
        case "deltype" if len(types) > 1:
            ops.delete_type(store, rnd.choice(types[1:]), reassign=rnd.random() < 0.8)
        case "typefield":
            ops.add_field_def(store, "type", rnd.choice(types), rnd.choice(["n", "m", "k"]),
                              rnd.choice(list(VALUES)), default_value=None)
        case "promote":
            adhoc = store.read("SELECT id FROM field_def WHERE owner_kind = 'node'")
            if adhoc:
                ops.promote_field(store, rnd.choice(adhoc)["id"])
        case "renametag":
            rename_tag(store, rnd.choice(["a", "x", "q", "y"]), rnd.choice(["a", "x", "w"]))


def assert_consistent(store: Store) -> None:
    issues = [i for i in check(store) if i.kind != "missing_required"]
    assert issues == [], issues
    fresh = NodeIndex(store.conn)
    assert {i: (e.parent_id, e.position, e.name, e.type_id, e.deleted_at)
            for i, e in fresh.entries.items()} == index_snapshot(store)


@pytest.mark.parametrize("seed", range(12))
def test_random_sequences(seed):
    rnd = random.Random(seed)
    store = Store.memory(undo_depth=10_000)
    start = dump(store)
    errors = 0
    for _ in range(150):
        try:
            step(store, rnd)
        except TreenodeError:
            errors += 1
        assert_consistent(store)
    end = dump(store), index_snapshot(store)
    while store.undo():
        pass
    assert dump(store) == start
    assert_consistent(store)
    while store.redo():
        pass
    assert (dump(store), index_snapshot(store)) == end
    assert_consistent(store)
    assert errors < 150
