import pytest

from conftest import assert_undo_roundtrip
from treenode.core import ops
from treenode.errors import MoveError, NotFoundError, ValidationError


def names(store, parent=None):
    return [store.index.get(i).name for i in store.index.children(parent)]


def build(store):
    """A(A1, A2(A2a)), B, C"""
    ids = {}
    ids["A"] = ops.create_node(store, "A")
    ids["B"] = ops.create_node(store, "B")
    ids["C"] = ops.create_node(store, "C")
    ids["A1"] = ops.create_node(store, "A1", ids["A"])
    ids["A2"] = ops.create_node(store, "A2", ids["A"])
    ids["A2a"] = ops.create_node(store, "A2a", ids["A2"])
    return ids


def test_create_positions(store):
    ids = build(store)
    ops.create_node(store, "first", position=0)
    ops.create_node(store, "mid", ids["A"], position=1)
    assert names(store) == ["first", "A", "B", "C"]
    assert names(store, ids["A"]) == ["A1", "mid", "A2"]
    assert store.index.path(ids["A2a"]) == "A/A2/A2a"


def test_empty_name_rejected(store):
    with pytest.raises(ValidationError):
        ops.create_node(store, "  ")


def test_bulk_move_preserves_order_and_undo(store):
    ids = build(store)
    # selection given out of order, including a descendant of a selected node
    sel = [ids["C"], ids["A2a"], ids["A"]]
    moved = assert_undo_roundtrip(store, lambda: ops.move_nodes(store, sel, ids["B"]))
    assert moved == [ids["A"], ids["C"]]
    assert names(store) == ["B"]
    assert names(store, ids["B"]) == ["A", "C"]
    assert store.index.path(ids["A2a"]) == "B/A/A2/A2a"


def test_move_with_position_anchor(store):
    ids = build(store)
    x = ops.create_node(store, "X")
    ops.move_nodes(store, [x, ids["C"]], None, position=1)
    assert names(store) == ["A", "C", "X", "B"]


def test_move_into_own_subtree_rejected(store):
    ids = build(store)
    with pytest.raises(MoveError):
        ops.move_nodes(store, [ids["A"]], ids["A2a"])
    assert names(store) == ["A", "B", "C"]


def test_shift_indent_outdent(store):
    ids = build(store)
    assert_undo_roundtrip(store, lambda: ops.shift_node(store, ids["C"], -1))
    assert names(store) == ["A", "C", "B"]
    assert not ops.shift_node(store, ids["A"], -1)
    assert_undo_roundtrip(store, lambda: ops.indent_nodes(store, [ids["C"], ids["B"]]))
    assert names(store) == ["A"]
    assert names(store, ids["A"]) == ["A1", "A2", "C", "B"]
    assert_undo_roundtrip(store, lambda: ops.outdent_nodes(store, [ids["C"], ids["B"]]))
    assert names(store) == ["A", "C", "B"]


def test_sort_children(store):
    p = ops.create_node(store, "P")
    for n in ["b", "C", "a"]:
        ops.create_node(store, n, p)
    assert_undo_roundtrip(store, lambda: ops.sort_children(store, p, "name"))
    assert names(store, p) == ["a", "b", "C"]
    ops.sort_children(store, p, "name", descending=True)
    assert names(store, p) == ["C", "b", "a"]


def test_sort_by_field_missing_last(store):
    p = ops.create_node(store, "P")
    kids = [ops.create_node(store, n, p) for n in ["x", "y", "z"]]
    for k, v in zip(kids[:2], ["5", "2"]):
        d = ops.add_field_def(store, "node", k, "price", "integer")
        ops.set_field_value(store, k, d, v)
    ops.sort_children(store, p, "price")
    assert names(store, p) == ["y", "x", "z"]


def test_trash_restore(store):
    ids = build(store)
    batch = assert_undo_roundtrip(store, lambda: ops.trash_nodes(store, [ids["A2"], ids["B"]]))
    assert names(store) == ["A", "C"]
    assert names(store, ids["A"]) == ["A1"]
    assert not store.index.is_live(ids["A2a"])
    assert {r["id"] for r in ops.trash_items(store)} == {ids["A2"], ids["B"]}
    with pytest.raises(NotFoundError):
        ops.create_node(store, "child", ids["A2"])
    assert_undo_roundtrip(store, lambda: ops.restore_batch(store, batch))
    assert names(store) == ["A", "B", "C"]
    assert names(store, ids["A"]) == ["A1", "A2"]
    assert names(store, ids["A2"]) == ["A2a"]


def test_restore_falls_back_to_top_level(store):
    ids = build(store)
    ops.trash_nodes(store, [ids["A2a"]])
    ops.trash_nodes(store, [ids["A"]])
    fallback = ops.restore_nodes(store, [ids["A2a"]])
    assert fallback == [ids["A2a"]]
    assert names(store) == ["B", "C", "A2a"]


def test_purge_undoable(store):
    ids = build(store)
    d = ops.add_field_def(store, "node", ids["B"], "link", "node_link")
    ops.set_field_value(store, ids["B"], d, str(ids["A2a"]))
    ops.add_manual_tags(store, [ids["A2a"]], ["x"])
    ops.set_bookmark(store, ids["A2"], letter="a")
    ops.trash_nodes(store, [ids["A"]])
    with pytest.raises(ValidationError):
        ops.purge_nodes(store, [ids["B"]])
    assert_undo_roundtrip(store, lambda: ops.empty_trash(store))
    assert ids["A2a"] not in store.index
    assert ops.node_values(store, ids["B"]) == {}
    assert store.read("SELECT * FROM bookmark") == []


def test_clone_deep_and_shallow(store):
    ids = build(store)
    ops.add_manual_tags(store, [ids["A2"]], ["t"])
    d = ops.add_field_def(store, "node", ids["A2"], "n", "integer")
    ops.set_field_value(store, ids["A2"], d, "7")
    (c,) = assert_undo_roundtrip(store, lambda: ops.clone_nodes(store, [ids["A2"]], ids["B"]))
    assert names(store, ids["B"]) == ["A2"]
    assert names(store, c) == ["A2a"]
    assert ops.effective_tags(store, c) == {"t": {"manual"}}
    (cd,) = ops.node_fields(store, c)
    assert cd.id != d and ops.node_values(store, c) == {cd.id: 7}
    (s,) = ops.clone_nodes(store, [ids["A"]], None, deep=False)
    assert names(store, s) == []


def test_clone_into_own_subtree_terminates(store):
    ids = build(store)
    (c,) = ops.clone_nodes(store, [ids["A"]], ids["A2a"])
    assert store.index.path(c) == "A/A2/A2a/A"
    assert [store.index.get(i).name for i in store.index.descendants(c)] == ["A1", "A2", "A2a"]


def test_parsed_and_manual_tags(store):
    a = ops.create_node(store, "Buy milk #Shopping", notes="see #urgent")
    assert ops.effective_tags(store, a) == {"shopping": {"parsed"}, "urgent": {"parsed"}}
    ops.add_manual_tags(store, [a], ["#Shopping", "home"])
    assert ops.effective_tags(store, a)["shopping"] == {"parsed", "manual"}
    assert_undo_roundtrip(store, lambda: ops.set_notes(store, a, "nothing"))
    assert "urgent" not in ops.effective_tags(store, a)
    d = ops.add_field_def(store, "node", a, "where", "string")
    ops.set_field_value(store, a, d, "at #shop/local")
    assert "shop/local" in ops.effective_tags(store, a)
    ops.remove_manual_tags(store, [a], ["home"])
    assert "home" not in ops.effective_tags(store, a)


def test_index_search(store):
    ids = build(store)
    assert store.index.search("a2") == [ids["A2"], ids["A2a"]]
    assert store.index.search("A", root=ids["A2"]) == [ids["A2a"]]
    ops.trash_nodes(store, [ids["A2"]])
    assert store.index.search("a2") == []


def test_shift_nodes_block(store):
    p = ops.create_node(store, "P")
    a, b, c, d = (ops.create_node(store, n, p) for n in "abcd")
    assert ops.shift_nodes(store, [b, c], -1)
    assert names(store, p) == ["b", "c", "a", "d"]
    assert not ops.shift_nodes(store, [b, c], -1)  # b at top blocks c
    assert ops.shift_nodes(store, [b, c], 1)
    assert names(store, p) == ["a", "b", "c", "d"]
    assert store.undo() == "Move down"
    assert names(store, p) == ["b", "c", "a", "d"]


def test_restore_batch_keeps_sibling_order(store):
    ids = [ops.create_node(store, n) for n in "abcd"]
    b = ops.trash_nodes(store, [ids[1], ids[2]])
    ops.restore_batch(store, b)
    assert names(store) == ["a", "b", "c", "d"]


def test_index_find_order_and_wrap(store):
    ids = build(store)  # A(A1, A2(A2a)), B, C
    idx = store.index
    assert idx.find("a", ids["A1"]) == ids["A2"]
    assert idx.find("a", ids["A2a"]) == ids["A"]                      # wraps
    assert idx.find("a", ids["A1"], include_start=True) == ids["A1"]
    assert idx.find("a", ids["A1"], backwards=True) == ids["A"]
    assert idx.find("a", ids["A"], backwards=True) == ids["A2a"]      # wraps backwards
    assert idx.find("a", ids["C"], backwards=True) == ids["A2a"]
    assert idx.find("a2", None) == ids["A2"]
    assert idx.find("a2", None, backwards=True) == ids["A2a"]
    assert idx.find("zz", ids["A"]) is None
    assert idx.find("a", ids["A"], root=ids["A2"]) == ids["A2a"]
