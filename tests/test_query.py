import pytest

from treenode.core import ops
from treenode.core.query import QueryError, parse_query, run_query, tokenize


@pytest.fixture
def tree(store):
    inv = ops.create_type(store, "Invoice")
    sub = ops.create_type(store, "Big Invoice", inv)
    ops.set_type_default_tags(store, inv, ["money"])
    amt = ops.add_field_def(store, "type", inv, "amount", "currency")
    due = ops.add_field_def(store, "type", inv, "due", "date")
    ids = {}
    ids["proj"] = ops.create_node(store, "Projects")
    ids["acme"] = ops.create_node(store, "Acme Corp #client", ids["proj"])
    ids["i1"] = ops.create_node(store, "Invoice 1", ids["acme"], type_id=inv, notes="paid #done")
    ids["i2"] = ops.create_node(store, "Invoice 2", ids["acme"], type_id=sub)
    ids["other"] = ops.create_node(store, "Other #urgent")
    ops.set_field_value(store, ids["i1"], amt, "100 AUD")
    ops.set_field_value(store, ids["i2"], amt, "250 USD")
    ops.set_field_value(store, ids["i1"], due, "2026-12-01")
    ops.add_manual_tags(store, [ids["proj"]], ["work/admin"])
    return ids


def q(store, text, **kw):
    return run_query(store, text, **kw)


def test_tokenize():
    assert tokenize('a  "b c" under:"x y" -"#q"') == ["a", "b c", "under:x y", "-#q"]
    with pytest.raises(QueryError):
        tokenize('"open')


def test_parse_terms():
    t = parse_query('-#Done price>=10 type:"Big Invoice" foo')
    assert [(x.kind, x.negate) for x in t] == [("tag", True), ("cmp", False), ("type", False), ("name", False)]
    assert t[1].field == "price" and t[1].op == ">=" and t[1].value == "10"


def test_tags(store, tree):
    assert q(store, "#client") == [tree["acme"]]
    assert q(store, "#money") == [tree["i1"], tree["i2"]]          # type default tag, inherited
    assert q(store, "#work/*") == [tree["proj"]]
    assert q(store, "#work") == []
    assert q(store, "#money -#done") == [tree["i2"]]


def test_type_name_notes_under(store, tree):
    assert q(store, "type:invoice") == [tree["i1"], tree["i2"]]
    assert q(store, 'type:"Big Invoice"') == [tree["i2"]]
    assert q(store, "name:invoice") == [tree["i1"], tree["i2"]]
    assert q(store, "invoice 2") == [tree["i2"]]                     # bare words ANDed
    assert q(store, "notes:PAID") == [tree["i1"]]
    assert q(store, 'under:"Projects/Acme Corp #client"') == [tree["i1"], tree["i2"]]
    assert q(store, "under:Projects -type:Invoice") == [tree["acme"]]
    with pytest.raises(QueryError):
        q(store, "under:nothing")
    with pytest.raises(QueryError):
        q(store, "type:nothing")


def test_field_compare(store, tree):
    assert q(store, "has:amount") == [tree["i1"], tree["i2"]]
    assert q(store, "amount>150") == [tree["i2"]]
    assert q(store, "amount>50AUD") == []  # '50AUD' is not parseable -> no match
    assert q(store, '"amount>50 AUD"') == [tree["i1"]]   # currency named: same code only
    assert q(store, "amount<=100") == [tree["i1"]]
    assert q(store, "due<2027-01-01") == [tree["i1"]]
    assert q(store, "amount~usd") == [tree["i2"]]
    assert q(store, "amount!=100") == [tree["i2"]]


def test_root_and_trash(store, tree):
    assert q(store, "name:i", root=tree["acme"]) == [tree["i1"], tree["i2"]]
    ops.trash_nodes(store, [tree["other"]])
    assert q(store, "#urgent") == []
    assert q(store, "is:trashed #urgent") == [tree["other"]]


def test_field_names_with_spaces(store):
    n = ops.create_node(store, "n")
    d = ops.add_field_def(store, "node", n, "unit price", "float")
    ops.set_field_value(store, n, d, "4.5")
    assert run_query(store, '"unit price>3"') == [n]
    assert run_query(store, '"unit price <= 3"') == []
    assert run_query(store, 'has:"unit price"') == [n]
