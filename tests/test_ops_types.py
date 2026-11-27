from decimal import Decimal

import pytest

from conftest import assert_undo_roundtrip
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.fields import Money
from treenode.db.schema import ROOT_TYPE_ID
from treenode.errors import MoveError, NameConflictError, TypeInUseError, ValidationError


def fields_by_name(store, nid):
    vals = ops.node_values(store, nid)
    return {d.name: (d.is_adhoc, vals.get(d.id)) for d in ops.node_fields(store, nid)}


def test_inheritance_and_overrides(store):
    doc = ops.create_type(store, "Document", icon="D", color="blue")
    inv = ops.create_type(store, "Invoice", doc)
    ops.set_type_default_tags(store, doc, ["#paper"])
    ops.set_type_default_tags(store, inv, ["money"])
    title = ops.add_field_def(store, "type", doc, "title", "string")
    amount = ops.add_field_def(store, "type", inv, "amount", "currency", default_value="0 AUD")
    assert [d.name for d in T.effective_type_fields(store, inv)] == ["title", "amount"]
    assert T.effective_icon(store, inv) == "D"
    assert T.default_tags(store, inv) == {"paper", "money"}

    ops.set_field_override(store, inv, title, required=True, max_value="10")
    eff = {d.name: d for d in T.effective_type_fields(store, inv)}
    assert eff["title"].id == title and eff["title"].required and eff["title"].max_value == "10"
    assert not {d.name: d for d in T.effective_type_fields(store, doc)}["title"].required

    n = ops.create_node(store, "inv 1", type_id=inv)
    assert fields_by_name(store, n) == {"title": (False, None), "amount": (False, Money(Decimal("0"), "AUD"))}
    assert [d.name for d in ops.missing_required(store, n)] == ["title"]
    with pytest.raises(ValidationError):
        ops.set_field_value(store, n, title, "far too long title")
    ops.set_field_value(store, n, title, "ok")
    with pytest.raises(ValidationError):
        ops.clear_field_value(store, n, title)
    assert ops.effective_tags(store, n) == {"paper": {"type"}, "money": {"type"}}
    with pytest.raises(ValidationError):
        ops.set_field_override(store, doc, amount, required=True)  # not inherited by doc


def test_field_name_conflicts(store):
    doc = ops.create_type(store, "Document")
    inv = ops.create_type(store, "Invoice", doc)
    ops.add_field_def(store, "type", inv, "amount", "float")
    with pytest.raises(NameConflictError):
        ops.add_field_def(store, "type", doc, "Amount", "float")  # descendant has it
    with pytest.raises(NameConflictError):
        ops.add_field_def(store, "type", inv, "amount", "float")
    n = ops.create_node(store, "n", type_id=inv)
    with pytest.raises(NameConflictError):
        ops.add_field_def(store, "node", n, "AMOUNT", "string")
    with pytest.raises(NameConflictError):
        ops.create_type(store, "invoice")


def test_change_type_preserves_data(store):
    a = ops.create_type(store, "A")
    b = ops.create_type(store, "B")
    fa = ops.add_field_def(store, "type", a, "size", "integer")
    ops.add_field_def(store, "type", a, "only_a", "string")
    ops.add_field_def(store, "type", b, "size", "float")
    n = ops.create_node(store, "n", type_id=a)
    ops.set_field_value(store, n, fa, "3")
    ops.set_field_value(store, n, [d.id for d in ops.node_fields(store, n) if d.name == "only_a"][0], "keep me #kept")
    assert_undo_roundtrip(store, lambda: ops.change_node_type(store, [n], b))
    assert fields_by_name(store, n) == {"size": (False, 3.0), "only_a": (True, "keep me #kept")}
    assert ops.effective_tags(store, n) == {"kept": {"parsed"}}
    # back to A: ad-hoc only_a absorbed into A's field; size converts back
    ops.change_node_type(store, [n], a)
    assert fields_by_name(store, n) == {"size": (False, 3), "only_a": (False, "keep me #kept")}


def test_unconvertible_value_becomes_old_adhoc(store):
    a = ops.create_type(store, "A")
    b = ops.create_type(store, "B")
    fa = ops.add_field_def(store, "type", a, "size", "string")
    ops.add_field_def(store, "type", b, "size", "integer")
    n = ops.create_node(store, "n", type_id=a)
    ops.set_field_value(store, n, fa, "large")
    ops.change_node_type(store, [n], b)
    assert fields_by_name(store, n) == {"size": (False, None), "size (old)": (True, "large")}


def test_adding_type_field_absorbs_adhoc(store):
    t = ops.create_type(store, "T")
    n1 = ops.create_node(store, "n1", type_id=t)
    n2 = ops.create_node(store, "n2", type_id=t)
    d1 = ops.add_field_def(store, "node", n1, "qty", "string")
    d2 = ops.add_field_def(store, "node", n2, "qty", "string")
    ops.set_field_value(store, n1, d1, "4")
    ops.set_field_value(store, n2, d2, "lots")
    assert_undo_roundtrip(store, lambda: ops.add_field_def(store, "type", t, "qty", "integer"))
    assert fields_by_name(store, n1) == {"qty": (False, 4)}
    assert fields_by_name(store, n2) == {"qty": (False, None), "qty (old)": (True, "lots")}


def test_promote_field(store):
    t = ops.create_type(store, "T")
    n1 = ops.create_node(store, "n1", type_id=t)
    n2 = ops.create_node(store, "n2", type_id=t)
    d1 = ops.add_field_def(store, "node", n1, "price", "currency", rollup="sum")
    d2 = ops.add_field_def(store, "node", n2, "Price", "string")
    ops.set_field_value(store, n1, d1, "5 USD")
    ops.set_field_value(store, n2, d2, "7")
    new = assert_undo_roundtrip(store, lambda: ops.promote_field(store, d1))
    assert T.own_field_defs(store, "type", t)[0].rollup == "sum"
    assert ops.node_values(store, n1) == {new: Money(Decimal("5"), "USD")}
    assert ops.node_values(store, n2) == {new: Money(Decimal("7"), "AUD")}
    assert T.own_field_defs(store, "node", n2) == []


def test_delete_type(store):
    doc = ops.create_type(store, "Document")
    inv = ops.create_type(store, "Invoice", doc)
    f = ops.add_field_def(store, "type", doc, "title", "string")
    ops.set_type_default_tags(store, doc, ["paper"])
    n = ops.create_node(store, "d", type_id=doc)
    m = ops.create_node(store, "i", type_id=inv)
    ops.set_field_value(store, n, f, "T1")
    ops.set_field_value(store, m, f, "T2")
    with pytest.raises(TypeInUseError):
        ops.delete_type(store, doc)
    assert_undo_roundtrip(store, lambda: ops.delete_type(store, doc, reassign=True))
    assert T.get_type(store, inv).parent_id == ROOT_TYPE_ID
    assert store.get("node", n)["type_id"] == ROOT_TYPE_ID
    assert fields_by_name(store, n) == {"title": (True, "T1")}
    assert fields_by_name(store, m) == {"title": (True, "T2")}
    with pytest.raises(ValidationError):
        ops.delete_type(store, ROOT_TYPE_ID)


def test_move_type(store):
    a = ops.create_type(store, "A")
    b = ops.create_type(store, "B")
    c = ops.create_type(store, "C", a)
    ops.add_field_def(store, "type", a, "x", "integer", default_value="1")
    ops.add_field_def(store, "type", b, "y", "integer", default_value="2")
    n = ops.create_node(store, "n", type_id=c)
    assert fields_by_name(store, n) == {"x": (False, 1)}
    assert_undo_roundtrip(store, lambda: ops.move_type(store, c, b))
    assert fields_by_name(store, n) == {"y": (False, 2), "x": (True, 1)}
    ops.add_field_def(store, "type", c, "z", "string")
    with pytest.raises(MoveError):
        ops.move_type(store, b, c)  # cycle
    zz = ops.create_type(store, "Z")
    ops.add_field_def(store, "type", zz, "z", "string")
    with pytest.raises(NameConflictError):
        ops.move_type(store, c, zz)


def test_update_field_def_kind_change(store):
    t = ops.create_type(store, "T")
    f = ops.add_field_def(store, "type", t, "n", "string")
    a = ops.create_node(store, "a", type_id=t)
    b = ops.create_node(store, "b", type_id=t)
    ops.set_field_value(store, a, f, "12")
    ops.set_field_value(store, b, f, "x")
    with pytest.raises(ValidationError):
        ops.update_field_def(store, f, kind="integer")
    ops.set_field_value(store, b, f, "3")
    assert_undo_roundtrip(store, lambda: ops.update_field_def(store, f, kind="integer", name="count"))
    assert fields_by_name(store, a) == {"count": (False, 12)}


def test_delete_field_def(store):
    n = ops.create_node(store, "n")
    d = ops.add_field_def(store, "node", n, "note", "string")
    ops.set_field_value(store, n, d, "#tagged")
    assert ops.effective_tags(store, n) == {"tagged": {"parsed"}}
    assert_undo_roundtrip(store, lambda: ops.delete_field_def(store, d))
    assert ops.node_fields(store, n) == []
    assert ops.effective_tags(store, n) == {}


def test_link_field_validation(store):
    n = ops.create_node(store, "n")
    d = ops.add_field_def(store, "node", n, "ref", "node_link")
    with pytest.raises(ValidationError):
        ops.set_field_value(store, n, d, "999")
    ops.set_field_value(store, n, d, f"#{n}")
    assert ops.node_values(store, n) == {d: n}


def test_change_type_drops_unchecked_checkbox_preserves_checked(store):
    todo = ops.create_type(store, "Todo")
    ops.set_type_child_type(store, todo, todo)
    comp = ops.add_field_def(store, "type", todo, "Completed", "checkbox",
                             default_value="false", allow_cancelled=True)

    untouched = ops.create_node(store, "untouched", type_id=todo)
    checked = ops.create_node(store, "checked", type_id=todo)
    ops.set_field_value(store, checked, comp, "true")

    # Changing Todo -> Node drops unchecked Completed=false without demoting it
    # to an ad-hoc field, while preserving checked/cancelled values as ad-hoc.
    assert_undo_roundtrip(store, lambda: ops.change_node_type(store, [untouched, checked], 1))
    assert fields_by_name(store, untouched) == {}
    assert fields_by_name(store, checked) == {"Completed": (True, True)}

    # Even without a default_value, an unchecked checkbox (False) is not demoted to ad-hoc.
    t2 = ops.create_type(store, "CheckOnly")
    c2 = ops.add_field_def(store, "type", t2, "done", "checkbox")
    n2 = ops.create_node(store, "n2", type_id=t2)
    ops.set_field_value(store, n2, c2, "true")
    ops.set_field_value(store, n2, c2, "false")  # writes 'false' row
    ops.change_node_type(store, [n2], 1)
    assert fields_by_name(store, n2) == {}


def test_bookmarks_and_searches(store):
    n = ops.create_node(store, "n")
    m = ops.create_node(store, "m")
    ops.set_bookmark(store, n, letter="a")
    ops.set_bookmark(store, m, letter="a")  # replaces
    assert [(b["letter"], b["node_id"]) for b in store.read("SELECT * FROM bookmark")] == [("a", m)]
    s = ops.save_search(store, "urgent", "#urgent")
    assert ops.save_search(store, "urgent", "#urgent -#done") == s
    assert store.get("saved_search", s)["query"] == "#urgent -#done"
