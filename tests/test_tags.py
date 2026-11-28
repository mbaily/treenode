import pytest

from treenode.core import ops
from treenode.core.tagops import all_tags
from treenode.core.tags import normalize_tag, normalize_tag_pattern, parse_tags, tag_matches


@pytest.mark.parametrize("text,tags", [
    ("#1", []),
    ("#3ewgw", ["3ewgw"]),
    ("#@weggw", ["@weggw"]),
    ("##", []),
    ("#@", []),
    ("#a-b", ["a-b"]),
    ("#work/clientA", ["work/clienta"]),
    ("foo#bar", []),
    ("end of #sentence.", ["sentence"]),
    ("(#x)", ["x"]),
    ("#tag- and #dir/", ["tag", "dir"]),
    ("#Dup #dup #DUP", ["dup"]),
    ('"#quoted" [#br] {#cu}', ["quoted", "br", "cu"]),
    ("line1\n#next", ["next"]),
    ("#ünïcode", ["ünïcode"]),
    ("#a,#b", ["a"]),
    ("see [Tables](#tables) and [x]( #y)", ["y"]),
    ("[[#Heading]] [[Note#sec]] [#br]", ["br"]),
    ("# Heading\n## Sub #real", ["real"]),
])
def test_parse_tags(text, tags):
    assert parse_tags(text) == tags


def test_normalize_tag():
    assert normalize_tag("#Foo") == "foo"
    assert normalize_tag("bar/Baz") == "bar/baz"
    for bad in ("#1", "", "#", "a b", "##x"):
        with pytest.raises(ValueError):
            normalize_tag(bad)


def test_normalize_tag_pattern():
    assert normalize_tag_pattern("*") == "*"
    assert normalize_tag_pattern("#*") == "*"
    assert normalize_tag_pattern("work/*") == "work/*"
    assert normalize_tag_pattern("#*Errand*") == "*errand*"
    assert normalize_tag_pattern("a?b") == "a?b"
    for bad in ("", "#", "#1", "##*", "a:b", "a b"):
        with pytest.raises(ValueError):
            normalize_tag_pattern(bad)


def test_tag_matches():
    assert tag_matches("a/*", "a")
    assert tag_matches("a/*", "a/b")
    assert not tag_matches("a/*", "ab")
    assert tag_matches("a", "a")
    assert not tag_matches("a", "a/b")
    assert tag_matches("*", "anything")
    assert not tag_matches("*", "")
    assert tag_matches("*errand*", "home/errand-list")
    assert not tag_matches("*errand*", "home/chores")
    assert tag_matches("a?c", "abc")
    assert not tag_matches("a?c", "abbc")


def test_all_tags_scoped(store):
    a = ops.create_node(store, "A #work #open")
    b = ops.create_node(store, "B #work #done")
    c = ops.create_node(store, "C #personal")
    assert all_tags(store) == {"done": 1, "open": 1, "personal": 1, "work": 2}
    assert all_tags(store, node_ids=[a, c]) == {"open": 1, "personal": 1, "work": 1}
    assert all_tags(store, node_ids=[]) == {}
    ops.trash_nodes(store, [c])
    assert all_tags(store, node_ids=[a, c]) == {"open": 1, "work": 1}
    del b
