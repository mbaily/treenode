import pytest

from treenode.core.tags import normalize_tag, parse_tags, tag_matches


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
])
def test_parse_tags(text, tags):
    assert parse_tags(text) == tags


def test_normalize_tag():
    assert normalize_tag("#Foo") == "foo"
    assert normalize_tag("bar/Baz") == "bar/baz"
    for bad in ("#1", "", "#", "a b", "##x"):
        with pytest.raises(ValueError):
            normalize_tag(bad)


def test_tag_matches():
    assert tag_matches("a/*", "a")
    assert tag_matches("a/*", "a/b")
    assert not tag_matches("a/*", "ab")
    assert tag_matches("a", "a")
    assert not tag_matches("a", "a/b")
