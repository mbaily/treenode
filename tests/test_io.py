import json

import pytest

from conftest import dump
from treenode import clipboard
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.store import Store
from treenode.errors import ValidationError
from treenode.io import export_file, export_text, guess_format, import_file, import_text


def outline(store, parent=None, depth=0):
    out = []
    for c in store.index.children(parent):
        out.append("  " * depth + store.index.get(c).name)
        out += outline(store, c, depth + 1)
    return out


@pytest.fixture
def rich(store):
    doc = ops.create_type(store, "Doc", icon="D", color="red")
    inv = ops.create_type(store, "Invoice", doc)
    ops.set_type_default_tags(store, doc, ["paper"])
    title = ops.add_field_def(store, "type", doc, "title", "string")
    amt = ops.add_field_def(store, "type", inv, "amount", "currency", rollup="sum")
    ops.set_field_override(store, inv, title, required=True)
    root = ops.create_node(store, "Root #r", notes="line one\n\nline #two")
    i1 = ops.create_node(store, "Inv/1", root, type_id=inv)
    ops.set_field_value(store, i1, title, "T")
    ops.set_field_value(store, i1, amt, "12.50 USD")
    ops.create_node(store, "Child, with \"quotes\"", i1)
    other = ops.create_node(store, "Other")
    link = ops.add_field_def(store, "node", other, "see", "node_link")
    ops.set_field_value(store, other, link, str(i1))
    n = ops.add_field_def(store, "node", other, "n", "integer", min_value="0")
    ops.set_field_value(store, other, n, "3")
    ops.add_manual_tags(store, [other], ["m1"])
    ops.set_bookmark(store, i1, letter="i")
    ops.save_search(store, "money", "type:Invoice")
    return {"root": root, "i1": i1, "other": other}


def test_json_roundtrip_into_fresh_file(rich, store):
    text = export_text(store, "json")
    fresh = Store.memory()
    import_text(fresh, "json", text)
    again = export_text(fresh, "json")
    norm = lambda s: json.loads(s) | {"nodes": _strip_refs(json.loads(s)["nodes"]), "bookmarks": None}
    assert norm(again) == norm(text)
    i1 = fresh.index.children(fresh.index.roots()[0])[0]
    other = fresh.index.roots()[1]
    see = [d for d in ops.node_fields(fresh, other) if d.name == "see"][0]
    assert ops.node_values(fresh, other)[see.id] == i1
    assert fresh.read("SELECT letter, node_id FROM bookmark") == [{"letter": "i", "node_id": i1}]
    assert T.effective_type_fields(fresh, T.find_type(fresh, "Invoice").id)[0].required
    assert fresh.undo() == "Import json"
    assert fresh.index.roots() == []


def _strip_refs(nodes):
    out = []
    for n in nodes:
        n = dict(n)
        n.pop("ref")
        n["fields"] = [f if f["kind"] != "node_link" else f | {"value": None} for f in n["fields"]]
        n["children"] = _strip_refs(n["children"])
        out.append(n)
    return out


def test_json_reimport_same_file_reuses_types(rich, store):
    text = export_text(store, "json", [rich["i1"]])
    import_text(store, "json", text, rich["other"])
    assert len(T.all_types(store)) == 3
    assert outline(store)[-2:] == ["  Inv/1", "    Child, with \"quotes\""]


@pytest.mark.parametrize("fmt", ["txt", "md", "opml", "csv"])
def test_structure_roundtrip(rich, store, fmt):
    text = export_text(store, fmt)
    fresh = Store.memory()
    import_text(fresh, fmt, text)
    assert outline(fresh) == outline(store)


@pytest.mark.parametrize("fmt", ["md", "opml", "csv"])
def test_notes_roundtrip(rich, store, fmt):
    fresh = Store.memory()
    import_text(fresh, fmt, export_text(store, fmt))
    assert fresh.get("node", fresh.index.roots()[0])["notes"] == "line one\n\nline #two"
    assert ops.effective_tags(fresh, fresh.index.roots()[0]) == {"r": {"parsed"}, "two": {"parsed"}}


@pytest.mark.parametrize("fmt", ["opml", "csv"])
def test_types_tags_roundtrip(rich, store, fmt):
    fresh = Store.memory()
    import_text(fresh, fmt, export_text(store, fmt))
    other = fresh.index.roots()[1]
    assert "m1" in ops.effective_tags(fresh, other)
    i1 = fresh.index.children(fresh.index.roots()[0])[0]
    assert T.get_type(fresh, fresh.get("node", i1)["type_id"]).name == "Invoice"


def test_csv_fields_and_path_mode(store):
    text = "path,type,amount,colour\nA,,,\nA/B,,5,red\nX\\/Y/Z,,,\n"
    import_text(store, "csv", text)
    assert outline(store) == ["A", "  B", "X/Y", "  Z"]
    b = store.index.children(store.index.roots()[0])[0]
    vals = {d.name: ops.node_values(store, b).get(d.id) for d in ops.node_fields(store, b)}
    assert vals == {"amount": "5", "colour": "red"}


def test_csv_bad_value_rolls_back(store):
    t = ops.create_type(store, "T")
    ops.add_field_def(store, "type", t, "n", "integer")
    before = dump(store)
    with pytest.raises(ValidationError, match="line 3"):
        import_text(store, "csv", "name,type,n\na,T,1\nb,T,x\n")
    assert dump(store) == before


def test_markdown_headings_and_lists(store):
    md = "# Top\nintro para\n## Sub\n- a\n  - b\n    note for b\n1. c\n# Next\n"
    import_text(store, "md", md)
    assert outline(store) == ["Top", "  Sub", "    a", "      b", "    c", "Next"]
    top = store.index.roots()[0]
    assert store.get("node", top)["notes"] == "intro para"


def test_txt_tolerant_indent_and_bullets(store):
    import_text(store, "txt", "- a\n\t- b\n\t\tc\n  d\n")
    assert outline(store) == ["a", "  b", "    c", "  d"]


def test_import_under_parent_and_subtree_export(rich, store):
    assert export_text(store, "txt", [rich["i1"]]) == "Inv/1\n  Child, with \"quotes\"\n"
    new = import_text(store, "txt", "x\n  y\n", rich["other"])
    assert outline(store, rich["other"]) == ["x", "  y"] and len(new) == 1


def test_files_and_guess(tmp_path, rich, store):
    p = tmp_path / "out.opml"
    export_file(store, None, p)
    fresh = Store.memory()
    import_file(fresh, None, p)
    assert outline(fresh) == outline(store)
    assert guess_format("x.MD") == "md"
    with pytest.raises(ValidationError):
        guess_format("x.bin")
    with pytest.raises(ValidationError):
        import_text(store, "json", '{"format": "other"}')
    with pytest.raises(ValidationError):
        import_text(store, "opml", "<not-xml")


def test_clipboard_no_tools(monkeypatch):
    monkeypatch.setattr(clipboard.shutil, "which", lambda _: None)
    assert clipboard.copy("x") is False
    with pytest.raises(clipboard.ClipboardError):
        clipboard.paste()


def test_clipboard_uses_tool(monkeypatch):
    calls = []
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setattr(clipboard.shutil, "which", lambda c: c if c.startswith("wl-") else None)

    class R:
        stdout = "pasted"

    def fake_run(cmd, **kw):
        calls.append((cmd, kw.get("input")))
        return R()

    monkeypatch.setattr(clipboard.subprocess, "run", fake_run)
    assert clipboard.copy("hello")
    assert clipboard.paste() == "pasted"
    assert calls == [(["wl-copy"], "hello"), (["wl-paste", "--no-newline"], None)]


def test_csv_subtree_paths_escaped(store):
    a = ops.create_node(store, "a/b")
    c = ops.create_node(store, "c", a)
    text = export_text(store, "csv", [c])
    assert "a\\/b/c" in text


@pytest.mark.parametrize("fmt", ["txt", "md"])
def test_checkbox_import_adhoc_and_typed(store, fmt):
    # 1. Plain Node (no checkbox field on type): adds ad-hoc 'completed' checkbox
    if fmt == "txt":
        src = "[ ] open task\n  - [x] nested done\n[X] upper done\n- [C] cancelled item\n[c] lower cancelled\nplain item\n"
    else:
        src = "- [ ] open task\n  - [x] nested done\n- [X] upper done\n- [C] cancelled item\n- [c] lower cancelled\n- plain item\n"
    roots = import_text(store, fmt, src)
    assert [store.index.get(i).name for i in roots] == [
        "open task", "upper done", "cancelled item", "lower cancelled", "plain item",
    ]
    nested = store.index.children(roots[0])[0]
    assert store.index.get(nested).name == "nested done"

    def cb_info(nid):
        return [(d.name, d.is_adhoc, d.allow_cancelled, st) for d, st in ops.checkbox_states(store, nid)]

    assert cb_info(roots[0]) == [("completed", True, False, False)]
    assert cb_info(nested) == [("completed", True, False, True)]
    assert cb_info(roots[1]) == [("completed", True, False, True)]
    assert cb_info(roots[2]) == [("completed", True, True, "cancelled")]
    assert cb_info(roots[3]) == [("completed", True, True, "cancelled")]
    assert cb_info(roots[4]) == []

    # Undo cleanly removes created nodes and ad-hoc fields
    assert store.undo() == f"Import {fmt}"
    assert store.index.roots() == []


@pytest.mark.parametrize("fmt", ["txt", "md"])
def test_checkbox_import_uses_type_field_and_enables_cancelled(store, fmt):
    task_t = ops.create_type(store, "Task")
    ops.add_field_def(store, "type", task_t, "done", "checkbox", default_value="true")
    list_t = ops.create_type(store, "TaskList")
    ops.set_type_child_type(store, list_t, task_t)
    parent = ops.create_node(store, "Sprint", type_id=list_t)

    src = "- [ ] unchecked\n- [x] checked\n- [C] dropped\n"
    kids = import_text(store, fmt, src, parent)
    assert [store.index.get(i).name for i in kids] == ["unchecked", "checked", "dropped"]
    # Uses type's 'done' field (not ad-hoc), overrides default_value="true" for [ ], enables allow_cancelled for [C]
    for nid, want in zip(kids, [False, True, "cancelled"]):
        cbs = ops.checkbox_states(store, nid)
        assert len(cbs) == 1
        d, st = cbs[0]
        assert d.name == "done" and not d.is_adhoc
        assert d.allow_cancelled is True
        assert st == want


def test_checkbox_import_name_collision_fallback(store):
    t = ops.create_type(store, "Note")
    ops.add_field_def(store, "type", t, "completed", "string")
    holder = ops.create_type(store, "Folder")
    ops.set_type_child_type(store, holder, t)
    p = ops.create_node(store, "Folder", type_id=holder)
    nid, = import_text(store, "txt", "[x] Finish docs\n", p)
    cbs = ops.checkbox_states(store, nid)
    assert len(cbs) == 1 and cbs[0][0].name == "done" and cbs[0][1] is True


@pytest.mark.parametrize("fmt", ["txt", "md"])
def test_checkbox_literal_names_roundtrip(store, fmt):
    names = ["[ ] literal", "[x] done literal", "[C] cancel literal", "\\[ ] escaped", "- [ ] dash box", "[ ]"]
    for n in names:
        ops.create_node(store, n)
    exported = export_text(store, fmt)
    fresh = Store.memory()
    import_text(fresh, fmt, exported)
    assert [fresh.index.get(i).name for i in fresh.index.roots()] == names
    for i in fresh.index.roots():
        assert ops.checkbox_states(fresh, i) == []


def test_txt_import_as_siblings_below_and_above(store):
    p = ops.create_node(store, "Parent")
    a = ops.create_node(store, "A", p)
    b = ops.create_node(store, "B", p)
    import_text(store, "txt", "[x] X\n  SubX\n[ ] Y\n", where="below", target_id=a)
    assert outline(store, p) == ["A", "X", "  SubX", "Y", "B"]
    import_text(store, "txt", "Top0\n", where="above", target_id=a)
    assert outline(store, p) == ["Top0", "A", "X", "  SubX", "Y", "B"]
    del b
