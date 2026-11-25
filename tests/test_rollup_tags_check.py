from decimal import Decimal

from conftest import assert_undo_roundtrip
from treenode.core import ops
from treenode.core.check import check, repair
from treenode.core.rollup import rollups
from treenode.core.tagops import all_tags, rename_tag


def test_rollups(store):
    task = ops.create_type(store, "Task")
    ops.add_field_def(store, "type", task, "hours", "float", rollup="sum")
    cost = ops.add_field_def(store, "type", task, "cost", "currency", rollup="sum")
    p = ops.create_node(store, "P")
    a = ops.create_node(store, "a", p, type_id=task)
    b = ops.create_node(store, "b", a, type_id=task)
    c = ops.create_node(store, "c", p)
    d = ops.add_field_def(store, "node", c, "hours", "integer", rollup="max")
    hours = [x.id for x in ops.node_fields(store, a) if x.name == "hours"][0]
    ops.set_field_value(store, a, hours, "1.5")
    ops.set_field_value(store, b, hours, "2")
    ops.set_field_value(store, c, d, "4")
    ops.set_field_value(store, a, cost, "10 AUD")
    ops.set_field_value(store, b, cost, "5 USD")
    r = {(x.field, x.func): x for x in rollups(store, p)}
    assert r[("hours", "sum")].value == Decimal("7.5")
    assert r[("hours", "max")].value == Decimal("4")
    assert r[("cost", "sum")].value == {"AUD": Decimal("10"), "USD": Decimal("5")}
    assert r[("cost", "sum")].format() == "10 AUD + 5 USD"
    assert {(x.field, x.func): x.value for x in rollups(store, b)}[("hours", "sum")] is None


def test_all_tags_and_rename(store):
    t = ops.create_type(store, "T")
    ops.set_type_default_tags(store, t, ["work"])
    a = ops.create_node(store, "a #work/x and #Work.", notes="#other")
    b = ops.create_node(store, "b", type_id=t)
    f = ops.add_field_def(store, "node", b, "s", "string")
    ops.set_field_value(store, b, f, "see #work-")
    ops.add_manual_tags(store, [b], ["work/y"])
    assert all_tags(store) == {"other": 1, "work": 2, "work/x": 1, "work/y": 1}

    n = assert_undo_roundtrip(store, lambda: rename_tag(store, "#work", "job"))
    assert n == 2
    assert store.get("node", a)["name"] == "a #job/x and #job."
    assert ops.node_values(store, b)[f] == "see #job-"
    assert all_tags(store) == {"job": 2, "job/x": 1, "job/y": 1, "other": 1}
    # merge into existing
    rename_tag(store, "other", "job")
    assert all_tags(store)["job"] == 2 and "other" not in all_tags(store)


def test_check_clean_and_repair(store):
    a = ops.create_node(store, "A #x")
    b = ops.create_node(store, "B", a)
    c = ops.create_node(store, "C")
    assert check(store) == []
    # corrupt the file behind the store's back
    conn = store.conn
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("UPDATE node SET position = 5 WHERE id = ?", (c,))
    conn.execute("DELETE FROM node_tag WHERE node_id = ?", (a,))
    conn.execute("UPDATE node SET parent_id = 999 WHERE id = ?", (b,))
    d = ops.add_field_def(store, "node", c, "ref", "node_link")
    ops.set_field_value(store, c, d, str(a))
    conn.execute("UPDATE field_value SET value_text = '424242' WHERE node_id = ?", (c,))
    conn.execute("PRAGMA foreign_keys = ON")
    store.index.rebuild()
    kinds = {i.kind for i in check(store)}
    assert {"node_positions", "tag_cache", "node_orphan", "broken_link"} <= kinds
    repair(store)
    assert check(store) == []
    assert store.index.roots() == [a, c, b]
    assert ops.effective_tags(store, a) == {"x": {"parsed"}}


def test_check_cycle(store):
    a = ops.create_node(store, "A")
    b = ops.create_node(store, "B", a)
    store.conn.execute("UPDATE node SET parent_id = ? WHERE id = ?", (b, a))
    store.index.rebuild()
    assert {i.kind for i in check(store)} >= {"node_cycle"}
    repair(store)
    assert check(store) == []
    assert len(store.index.roots()) == 1


def test_missing_required_reported_not_repaired(store):
    t = ops.create_type(store, "T")
    ops.add_field_def(store, "type", t, "must", "string", required=True)
    n = ops.create_node(store, "n", type_id=t)
    (issue,) = check(store)
    assert issue.kind == "missing_required" and issue.ids == [n] and not issue.repairable
