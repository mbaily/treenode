"""Types can say what type new children get ('New children are'), e.g. a
'Todo list' whose children are 'Todo' items with a 'completed' checkbox."""

import sqlite3

import pytest

from conftest import assert_undo_roundtrip
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.store import Store
from treenode.io import export_text, import_text
from uihelp import run_ui


@pytest.fixture
def todo(store):
    item = ops.create_type(store, "Todo")
    done = ops.add_field_def(store, "type", item, "completed", "checkbox")
    lst = ops.create_type(store, "Todo list")
    ops.set_type_child_type(store, lst, item)
    top = ops.create_node(store, "Groceries", type_id=lst)
    return {"item": item, "list": lst, "done": done, "top": top}


def type_name(store, nid):
    return T.get_type(store, store.get("node", nid)["type_id"]).name


def test_children_get_the_child_type(store, todo):
    a = ops.create_node(store, "milk", todo["top"])
    assert type_name(store, a) == "Todo"
    assert [d.name for d, _ in ops.checkbox_states(store, a)] == ["completed"]
    assert ops.checkbox_states(store, todo["top"]) == []        # the list itself has no box
    grand = ops.create_node(store, "brand?", a)                  # Todo has no child type
    assert type_name(store, grand) == "Node"
    assert type_name(store, ops.create_node(store, "top level")) == "Node"
    explicit = ops.create_node(store, "note", todo["top"], type_id=1)
    assert type_name(store, explicit) == "Node"                  # an explicit type wins


def test_setting_is_inherited_by_subtypes_and_undoable(store, todo):
    sub = ops.create_type(store, "Shopping list", todo["list"])
    assert T.effective_child_type(store, sub) == todo["item"]
    other = ops.create_type(store, "Chore")
    assert_undo_roundtrip(store, lambda: ops.set_type_child_type(store, sub, other))
    assert T.effective_child_type(store, sub) == other
    ops.set_type_child_type(store, sub, None)
    assert T.effective_child_type(store, sub) == todo["item"]


def test_deleting_the_child_type_clears_the_setting(store, todo):
    assert_undo_roundtrip(store, lambda: ops.delete_type(store, todo["item"]))
    assert T.get_type(store, todo["list"]).child_type_id is None
    assert type_name(store, ops.create_node(store, "x", todo["top"])) == "Node"


def test_text_paste_under_a_list_makes_todos(store, todo):
    new = import_text(store, "txt", "eggs\nbread\n", todo["top"])
    assert [type_name(store, n) for n in new] == ["Todo", "Todo"]


def test_json_round_trip_keeps_child_type(store, todo):
    fresh = Store.memory()
    import_text(fresh, "json", export_text(store, "json"))
    lst = T.find_type(fresh, "Todo list")
    assert T.get_type(fresh, lst.child_type_id).name == "Todo"


def test_migrate_v2_file(tmp_path):
    p = tmp_path / "v2.db"
    Store.open(p).close()
    c = sqlite3.connect(p)
    c.executescript("ALTER TABLE type DROP COLUMN child_type_id;"
                    "UPDATE meta SET value = '2' WHERE key = 'schema_version';")
    c.commit()
    c.close()
    s = Store.open(p)
    from treenode.db.schema import SCHEMA_VERSION
    assert s.scalar("SELECT value FROM meta WHERE key = 'schema_version'") == str(SCHEMA_VERSION)
    t = ops.create_type(s, "L")
    ops.set_type_child_type(s, t, 1)
    s.close()


def test_migrate_v4_file_adds_allow_cancelled(tmp_path):
    p = tmp_path / "v4.db"
    Store.open(p).close()
    c = sqlite3.connect(p)
    c.executescript("ALTER TABLE field_def DROP COLUMN allow_cancelled;"
                    "UPDATE meta SET value = '4' WHERE key = 'schema_version';")
    c.commit()
    c.close()
    s = Store.open(p)
    from treenode.db.schema import SCHEMA_VERSION
    assert s.scalar("SELECT value FROM meta WHERE key = 'schema_version'") == str(SCHEMA_VERSION)
    t = ops.create_type(s, "Task")
    d = ops.add_field_def(s, "type", t, "done", "checkbox", allow_cancelled=True)
    assert ops.get_field_def(s, d).allow_cancelled is True
    s.close()


def test_tui_add_child_and_type_editor(store, todo):
    async def s(ui):
        await ui.press("a")                          # cursor on Groceries
        await ui.enter_text("apples")
        n = ui.node("apples")
        assert type_name(ui.store, n) == "Todo"
        assert str(ui.app.tree_screen.tree.get_row(1)).strip().startswith("☐ apples")
        # set it from the type editor
        await ui.press("g", "t")
        ui.screen.tree.move_cursor(ui.screen.tree.index_of(todo["item"]))
        await ui.press("e")
        i = next(k for k, r in enumerate(ui.screen.rows) if r.kind == "child")
        ui.screen.lst.move_cursor(i)
        await ui.press("enter")
        await ui.type("todo")
        await ui.press("enter")
        assert T.get_type(ui.store, todo["item"]).child_type_id == todo["item"]
    run_ui(store, s)


def _setup_mixed(store):
    """P (2 boxes) with children: none (0), one (1), two (2 boxes)."""
    t1 = ops.create_type(store, "One")
    ops.add_field_def(store, "type", t1, "done", "checkbox")
    t2 = ops.create_type(store, "Two", t1)
    ops.add_field_def(store, "type", t2, "urgent", "checkbox")
    p = ops.create_node(store, "Parent", type_id=t2)
    ops.create_node(store, "none", p, type_id=1)
    ops.create_node(store, "one", p, type_id=t1)
    ops.create_node(store, "two", p, type_id=t2)
    ops.set_expanded(store, p, True)
    return p


def test_tui_names_align_with_mixed_checkboxes(store):
    _setup_mixed(store)

    async def s(ui):
        tree = ui.app.tree_screen.tree
        rows = [str(tree.get_row(i)) for i in range(4)]
        col = {name: r.index(name) for r, name in zip(rows, ["Parent", "none", "one", "two"])}
        assert col["none"] == col["one"] == col["two"]           # siblings line up
        assert col["none"] == col["Parent"] + tree.indent        # one step under the parent
    run_ui(store, s)


def test_tui_checkbox_shortcut_toggles_cursor_node_and_undoes(store, todo):
    milk = ops.create_node(store, "milk", todo["top"])
    bread = ops.create_node(store, "bread", todo["top"])
    ops.set_expanded(store, todo["top"], True)

    async def s(ui):
        await ui.press("c")
        assert ui.status == "no checkbox fields on this node"
        await ui.press("z", "c")
        assert ui.visible() == ["Groceries"]
        await ui.press("z", "o", "j", "space")
        assert ui.app.selection == {milk}
        assert ui.cursor_name == "bread"

        await ui.press("c")
        assert ui.screen_name == "TreeScreen"
        assert ui.cursor_name == "bread"
        assert ui.app.selection == {milk}
        assert ops.node_values(store, milk) == {}
        assert ops.node_values(store, bread) == {todo["done"]: True}
        assert "☑ bread" in ui.screen.tree.get_row(ui.screen.tree.cursor).plain

        await ui.press("u")
        assert ops.node_values(store, bread) == {}
        assert "☐ bread" in ui.screen.tree.get_row(ui.screen.tree.cursor).plain
        await ui.press("ctrl+r")
        assert ops.node_values(store, bread) == {todo["done"]: True}
        await ui.press("c")
        assert ops.node_values(store, bread) == {todo["done"]: False}
        assert "☐ bread" in ui.screen.tree.get_row(ui.screen.tree.cursor).plain
    run_ui(store, s)


def test_tui_checkbox_shortcut_picks_one_of_several_fields(store, todo):
    milk = ops.create_node(store, "milk", todo["top"])
    urgent = ops.add_field_def(store, "node", milk, "urgent", "checkbox")
    ops.set_field_value(store, milk, todo["done"], True)
    ops.set_expanded(store, todo["top"], True)

    async def s(ui):
        await ui.press("j", "c")
        assert ui.screen_name == "PickerScreen"
        assert ui.screen.results.get_row(0).plain == "completed   checked"
        assert ui.screen.results.get_row(1).plain == "urgent   unchecked"
        await ui.press("escape")
        assert ui.cursor_name == "milk"
        assert ops.node_values(store, milk) == {todo["done"]: True}

        await ui.press("c")
        await ui.enter_text("urgent")
        assert ui.screen_name == "TreeScreen"
        assert ui.cursor_name == "milk"
        assert ops.node_values(store, milk) == {todo["done"]: True, urgent: True}
        assert "☑ ☑ milk" in ui.screen.tree.get_row(ui.screen.tree.cursor).plain
    run_ui(store, s)


def test_tui_checkbox_picker_rejects_a_replaced_field(store, todo):
    milk = ops.create_node(store, "milk", todo["top"])
    urgent = ops.add_field_def(store, "node", milk, "urgent", "checkbox")
    ops.set_expanded(store, todo["top"], True)

    async def s(ui):
        await ui.press("j", "c", "down")
        assert ui.screen_name == "PickerScreen"
        ops.delete_field_def(store, urgent)
        ops.add_field_def(store, "node", milk, "urgent", "checkbox")
        await ui.press("enter")
        assert ui.screen_name == "TreeScreen"
        assert ui.status == "checkbox field 'urgent' is no longer available"
        assert ops.node_values(store, milk) == {}
    run_ui(store, s)


def test_checkbox_cancelled_state_core_tui_query_and_json(store, todo):
    from treenode.core import fields as F
    from treenode.core.query import run_query

    milk = ops.create_node(store, "milk", todo["top"])
    ops.set_expanded(store, todo["top"], True)

    # Disabled by default
    assert ops.get_field_def(store, todo["done"]).allow_cancelled is False
    with pytest.raises(Exception, match="cancelled"):
        ops.set_field_value(store, milk, todo["done"], "cancelled")

    # Enable via TUI FieldDefScreen and cycle unchecked -> checked (green) -> cancelled (red) -> unchecked
    async def s(ui):
        await ui.press("g", "t")
        ui.screen.tree.move_cursor(ui.screen.tree.index_of(todo["item"]))
        await ui.press("e")
        i = next(k for k, r in enumerate(ui.screen.rows) if r.kind == "own")
        ui.screen.lst.move_cursor(i)
        await ui.press("enter")
        assert ui.screen_name == "FieldDefScreen"
        assert "allow_cancelled" in ui.screen.keys
        ui.screen.lst.move_cursor(ui.screen.keys.index("allow_cancelled"))
        await ui.press("enter")
        assert ops.get_field_def(ui.store, todo["done"]).allow_cancelled is True
        await ui.press("q", "q", "q")
        assert ui.screen_name == "TreeScreen"

        await ui.press("j")
        assert ui.cursor_name == "milk"
        await ui.press("c")
        assert ops.checkbox_states(ui.store, milk)[0][1] is True
        row_checked = ui.screen.tree.get_row(ui.screen.tree.cursor)
        assert "☑ milk" in row_checked.plain
        assert any("green" in str(sp.style) for sp in row_checked.spans)

        await ui.press("c")
        assert ops.checkbox_states(ui.store, milk)[0][1] == F.CANCELLED
        assert ui.status == "completed: cancelled"
        row_cancelled = ui.screen.tree.get_row(ui.screen.tree.cursor)
        assert "☒ milk" in row_cancelled.plain
        assert any("red" in str(sp.style) for sp in row_cancelled.spans)

        # Details screen displays red cancelled state and cycles back to unchecked
        await ui.press("e")
        det_row = next(r for r in ui.screen.rows if r.field is not None and r.field.id == todo["done"])
        assert "☒ cancelled" in det_row.text.plain
        assert any("red" in str(sp.style) for sp in det_row.text.spans)
        ui.screen.lst.move_cursor(ui.screen.rows.index(det_row))
        await ui.press("enter")
        assert ops.checkbox_states(ui.store, milk)[0][1] is False
        await ui.press("q")
    run_ui(store, s)

    # Query and JSON round-trip
    ops.set_field_value(store, milk, todo["done"], "cancelled")
    assert run_query(store, "completed=cancelled") == [milk]
    assert run_query(store, "completed=true") == []
    assert run_query(store, "completed=false") == []

    fresh = Store.memory()
    import_text(fresh, "json", export_text(store, "json"))
    t_fresh = T.find_type(fresh, "Todo")
    d_fresh = [d for d in T.effective_type_fields(fresh, t_fresh.id) if d.name == "completed"][0]
    assert d_fresh.allow_cancelled is True
    m_fresh = [i for i in fresh.index.walk() if fresh.index.get(i).name == "milk"][0]
    assert ops.checkbox_states(fresh, m_fresh)[0][1] == F.CANCELLED
