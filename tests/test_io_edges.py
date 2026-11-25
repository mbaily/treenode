"""Import/export edge cases seen in real-world files."""

import pytest

from treenode.core import ops
from treenode.core.store import Store
from treenode.errors import ValidationError
from treenode.io import export_text, import_file, import_text


def outline(store, parent=None, depth=0):
    out = []
    for c in store.index.children(parent):
        out.append("  " * depth + store.index.get(c).name)
        out += outline(store, c, depth + 1)
    return out


def test_csv_with_bom_and_crlf(store):
    import_text(store, "csv", "﻿path,notes\r\nA,n1\r\nA/B,\r\n")
    assert outline(store) == ["A", "  B"]


def test_csv_file_from_excel(tmp_path, store):
    p = tmp_path / "x.csv"
    p.write_bytes("﻿name,amount\r\nWidget,5\r\n".encode("utf-8"))
    import_file(store, None, p)
    assert outline(store) == ["Widget"]


@pytest.mark.parametrize("fmt", ["txt", "md", "opml", "json"])
def test_bom_tolerated(store, fmt):
    src = Store.memory()
    ops.create_node(src, "A")
    import_text(store, fmt, "﻿" + export_text(src, fmt))
    assert outline(store) == ["A"]


@pytest.mark.parametrize("fmt", ["txt", "md", "csv"])
def test_empty_input_imports_nothing(store, fmt):
    assert import_text(store, fmt, "") == []
    assert store.index.roots() == []


def test_empty_import_is_not_an_undo_step(store):
    import_text(store, "txt", "\n\n")
    assert store.undo_history() == []


def test_markdown_crlf_and_ordered_nested(store):
    import_text(store, "md", "1. one\r\n   1. one.a\r\n2. two\r\n")
    assert outline(store) == ["one", "  one.a", "two"]


def test_opml_without_text_attrs(store):
    import_text(store, "opml", '<opml version="2.0"><body><outline title="T"><outline/></outline>'
                               "</body></opml>")
    assert outline(store) == ["T", "  (untitled)"]


def test_opml_rejects_entities_bomb(store):
    bomb = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
            '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
            '<opml><body><outline text="&lol2;"/></body></opml>')
    try:
        import_text(store, "opml", bomb)
    except ValidationError:
        return
    # if accepted, expansion must be bounded (tiny here)
    assert len(store.index.get(store.index.roots()[0]).name) < 1000


def test_json_links_to_unexported_nodes_dropped():
    src = Store.memory()
    a = ops.create_node(src, "A")
    b = ops.create_node(src, "B")
    d = ops.add_field_def(src, "node", a, "see", "node_link")
    ops.set_field_value(src, a, d, str(b))
    text = export_text(src, "json", [a])
    dst = Store.memory()
    import_text(dst, "json", text)
    (na,) = dst.index.roots()
    assert ops.node_values(dst, na) == {}


def test_import_name_with_newlines_in_opml(store):
    import_text(store, "opml", '<opml><body><outline text="a&#10;b"/></body></opml>')
    assert outline(store) == ["a b"]


def test_import_into_readonly_refused(tmp_path):
    p = tmp_path / "r.db"
    Store.open(p).close()
    ro = Store.open(p, readonly=True)
    from treenode.errors import ReadOnlyError
    with pytest.raises(ReadOnlyError):
        import_text(ro, "txt", "x\n")
    ro.close()


def _deep(n):
    s = Store.memory()
    with s.action("deep") as tx:
        p = None
        for i in range(n):
            p = ops._create_node(tx, f"d{i}", p, None, 1)
    return s


@pytest.mark.parametrize("fmt", ["json", "opml", "md", "csv", "txt"])
def test_deep_tree_round_trip(fmt):
    s = _deep(3000)
    d = Store.memory()
    import_text(d, fmt, export_text(s, fmt))
    assert len(d.index.entries) == 3000
    assert len(d.index.ancestors(max(d.index.entries))) == 2999


def test_deep_tree_clone():
    s = _deep(3000)
    (c,) = ops.clone_nodes(s, s.index.roots(), None)
    assert len(s.index.descendants(c)) == 2999
    assert [s.index.get(i).name for i in s.index.descendants(c)[:3]] == ["d1", "d2", "d3"]


def test_flat_import_is_linear():
    import time
    s = Store.memory()
    t = time.perf_counter()
    import_text(s, "txt", "\n".join(f"row {i}" for i in range(20000)))
    assert time.perf_counter() - t < 15   # was ~4 minutes when quadratic
    assert [s.index.get(i).position for i in s.index.roots()] == list(range(20000))
