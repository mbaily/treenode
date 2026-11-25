import pytest

from conftest import assert_undo_roundtrip
from treenode.core import nodedoc, ops
from treenode.errors import ValidationError


@pytest.fixture
def node(store):
    n = ops.create_node(store, "Buy milk #shop", notes="#urgent\nsecond line")
    d = ops.add_field_def(store, "node", n, "where", "string")
    ops.set_field_value(store, n, d, "corner")
    ops.add_field_def(store, "node", n, "body", "text")
    ops.add_field_def(store, "node", n, "qty", "integer")
    ops.add_manual_tags(store, [n], ["home"])
    return n


def vals(store, n):
    v = ops.node_values(store, n)
    return {d.name: v.get(d.id) for d in ops.node_fields(store, n)}


def test_render_parse_roundtrip_is_noop(store, node):
    doc = nodedoc.parse(nodedoc.render(store, node))
    assert doc.name == "Buy milk #shop" and doc.tags == ["#home"]
    assert doc.notes == "#urgent\nsecond line"
    assert doc.fields == {"where": "corner", "body": ""}
    assert "qty" not in doc.fields                      # only text-type fields
    n = len(store.undo_history())
    assert nodedoc.apply(store, node, doc) is False
    assert len(store.undo_history()) == n


def test_apply_everything_in_one_undo_step(store, node):
    text = nodedoc.render(store, node)
    text = (text.replace("Name: Buy milk #shop", "Name: Buy oat milk #shop")
                .replace("Tags: #home", "Tags: #Errand")
                .replace("second line", "second line\n\n#later third")
                .replace("@@@ field: where\ncorner", "@@@ field: where\nbig store #x")
                .replace("@@@ field: body\n", "@@@ field: body\nline 1\nline 2\n"))
    assert_undo_roundtrip(store, lambda: nodedoc.apply(store, node, nodedoc.parse(text)))
    assert store.undo_history()[-1]["label"] == "Edit in editor"
    assert store.index.get(node).name == "Buy oat milk #shop"
    assert store.get("node", node)["notes"] == "#urgent\nsecond line\n\n#later third"
    assert vals(store, node)["where"] == "big store #x"
    assert vals(store, node)["body"] == "line 1\nline 2"
    tags = ops.effective_tags(store, node)
    assert tags["errand"] == {"manual"} and "home" not in tags
    assert {"shop", "urgent", "later", "x"} <= set(tags)


def test_empty_field_body_clears(store, node):
    text = nodedoc.render(store, node).replace("@@@ field: where\ncorner", "@@@ field: where\n")
    nodedoc.apply(store, node, nodedoc.parse(text))
    assert vals(store, node)["where"] is None


@pytest.mark.parametrize("mutate,msg", [
    (lambda t: t.replace("Name: Buy milk #shop", "Name:   "), "name cannot be empty"),
    (lambda t: t.replace("Name: Buy milk #shop\n", ""), "missing 'Name:'"),
    (lambda t: t.replace("Tags: #home", "Tags: #1"), "invalid tag"),
    (lambda t: t.replace("@@@ field: where\ncorner", "@@@ field: where\na\nb"), "single line"),
    (lambda t: t.replace("@@@ field: where", "@@@ field: nope"), "no text field named"),
    (lambda t: t.replace("@@@ notes", "@@@ bogus"), "unknown section"),
    (lambda t: t.replace("Tags: #home", "Tags: #home\nColour: red"), "unknown key"),
    (lambda t: t.replace("Tags: #home", "Tags: #home\njust words"), "expected 'Name:'"),
])
def test_errors_change_nothing(store, node, mutate, msg):
    from conftest import dump
    before = dump(store)
    with pytest.raises(ValidationError, match=msg):
        nodedoc.apply(store, node, nodedoc.parse(mutate(nodedoc.render(store, node))))
    assert dump(store) == before


def test_required_field_cannot_be_emptied(store):
    t = ops.create_type(store, "T")
    d = ops.add_field_def(store, "type", t, "title", "string", required=True)
    n = ops.create_node(store, "n", type_id=t)
    ops.set_field_value(store, n, d, "x")
    text = nodedoc.render(store, n).replace("@@@ field: title\nx", "@@@ field: title\n")
    with pytest.raises(ValidationError, match="required"):
        nodedoc.apply(store, n, nodedoc.parse(text))
