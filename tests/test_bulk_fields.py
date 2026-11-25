import pytest

from conftest import assert_undo_roundtrip
from treenode.core import ops
from treenode.errors import ValidationError


def fields(store, nid):
    v = ops.node_values(store, nid)
    return {d.name: (d.is_adhoc, v.get(d.id)) for d in ops.node_fields(store, nid)}


def test_add_to_many_skips_existing_and_sets_value(store):
    t = ops.create_type(store, "T")
    ops.add_field_def(store, "type", t, "price", "float")
    a = ops.create_node(store, "a")
    b = ops.create_node(store, "b", type_id=t)          # has 'price' from its type
    c = ops.create_node(store, "c")
    ops.add_field_def(store, "node", c, "Price", "string")
    r = assert_undo_roundtrip(store, lambda: ops.add_adhoc_field_to_many(
        store, [a, b, c], "price", "float", "2.5"))
    assert r == (1, 2)
    assert fields(store, a) == {"price": (True, 2.5)}
    assert store.undo_history()[-1]["label"] == "Add field 'price' to 3 nodes"
    with pytest.raises(ValidationError, match="already has"):
        ops.add_adhoc_field_to_many(store, [a, b], "price", "float")
    with pytest.raises(ValidationError, match="not a valid float"):
        ops.add_adhoc_field_to_many(store, [c], "qty", "float", "lots")
    assert "qty" not in fields(store, c)                 # all or nothing
    ops.add_adhoc_field_to_many(store, [a, c], "note", "string", "#tagged")
    assert "tagged" in ops.effective_tags(store, a)


def test_delete_from_many_and_list_names(store):
    t = ops.create_type(store, "T")
    ops.add_field_def(store, "type", t, "price", "float")
    a, b = ops.create_node(store, "a"), ops.create_node(store, "b", type_id=t)
    c = ops.create_node(store, "c")
    ops.add_adhoc_field_to_many(store, [a, c], "done", "checkbox")
    ops.add_adhoc_field_to_many(store, [a], "Note", "string", "x #n")
    assert ops.adhoc_field_names(store, [a, b, c]) == [("done", 2), ("Note", 1)]
    n = assert_undo_roundtrip(store, lambda: ops.delete_adhoc_field_from_many(store, [a, b, c], "DONE"))
    assert n == 2
    assert fields(store, a) == {"Note": (True, "x #n")} and fields(store, c) == {}
    assert "price" in fields(store, b)                   # type field untouched
    with pytest.raises(ValidationError, match="no selected node has"):
        ops.delete_adhoc_field_from_many(store, [b], "price")
    ops.delete_adhoc_field_from_many(store, [a], "note")
    assert "n" not in ops.effective_tags(store, a)       # parsed tags follow


def test_tui_field_command(store):
    from uihelp import run_ui
    a, b = ops.create_node(store, "a"), ops.create_node(store, "b")

    async def s(ui):
        await ui.press("space", "space")                 # select both
        await ui.cmd("field add done checkbox")
        assert "added field 'done' to 2 node(s)" in ui.status
        assert str(ui.app.tree_screen.tree.get_row(0)).strip().startswith("☐ a")
        await ui.cmd("field add price float 1.5")
        await ui.cmd("field")
        assert "done (2)" in ui.status and "price (2)" in ui.status
        await ui.cmd("field delete price")
        assert "deleted field 'price' from 2 node(s)" in ui.status
        await ui.press("u")
        assert "price" in [d.name for d in ops.node_fields(ui.store, a)]
        await ui.cmd("field nonsense")
        assert "usage" in ui.status
    run_ui(store, s)
    del b
