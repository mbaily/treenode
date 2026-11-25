"""Type tree, type editor and field definition screens."""

from treenode.core import ops
from treenode.core import typesys as T
from uihelp import run_ui


def type_names(ui):
    tree = ui.screen.tree
    return ["  " * d + T.get_type(ui.store, i).name for i, d in tree.items]


async def open_types(ui):
    await ui.press("g", "t")
    assert ui.screen_name == "TypeTreeScreen"


def test_create_rename_move_delete_types(store):
    async def s(ui):
        await open_types(ui)
        assert type_names(ui) == ["Node"]
        await ui.press("a")
        await ui.enter_text("Doc")
        await ui.press("o")
        await ui.enter_text("Task")
        await ui.press("O")
        await ui.enter_text("Event")
        assert type_names(ui) == ["Node", "  Doc", "  Event", "  Task"]
        await ui.press("greater_than_sign")    # Event under Doc
        assert type_names(ui) == ["Node", "  Doc", "    Event", "  Task"]
        await ui.press("less_than_sign")
        assert type_names(ui) == ["Node", "  Doc", "  Event", "  Task"]
        await ui.press("J")
        assert type_names(ui) == ["Node", "  Doc", "  Task", "  Event"]
        await ui.press("i", "ctrl+u")
        await ui.enter_text("Meeting")
        assert "  Meeting" in type_names(ui)
        await ui.press("i", "ctrl+u")
        await ui.enter_text("task")
        assert "already exists" in ui.status
        await ui.press("d", "d", "y")
        assert type_names(ui) == ["Node", "  Doc", "  Task"]
        await ui.press("u")
        assert "  Meeting" in type_names(ui)
        await ui.press("g", "g", "d", "d", "y")
        assert "built-in" in ui.status
        await ui.press("q")
        assert ui.screen_name == "TreeScreen"
    run_ui(store, s)


def test_delete_type_in_use_offers_reassign(store):
    doc = ops.create_type(store, "Doc")
    ops.create_node(store, "n", type_id=doc)

    async def s(ui):
        await open_types(ui)
        await ui.press("j", "d", "d", "y")
        assert "used by 1 node" in ui.status
        await ui.press("y")
        assert ui.store.get("node", ui.node("n"))["type_id"] == 1
        assert type_names(ui) == ["Node"]
    run_ui(store, s)


def test_move_type_with_picker_and_cycle_excluded(store):
    a = ops.create_type(store, "A")
    ops.create_type(store, "B")
    ops.create_type(store, "A1", a)

    async def s(ui):
        await open_types(ui)
        await ui.press("j", "M")
        names = [i.name for i in ui.screen.items]
        assert "A" not in names and "A1" not in names
        await ui.type("B")
        await ui.press("enter")
        assert type_names(ui) == ["Node", "  B", "    A", "      A1"]
    run_ui(store, s)


def test_type_editor_fields_style_tags(store):
    doc = ops.create_type(store, "Doc")
    inv = ops.create_type(store, "Invoice", doc)
    n = ops.create_node(store, "n", type_id=inv)

    async def s(ui):
        await open_types(ui)
        await ui.press("j", "e")
        assert ui.screen_name == "TypeEditorScreen"
        assert ui.screen.type_id == doc
        # icon, colour, tags
        ui.screen.lst.move_cursor(2)
        await ui.press("enter")
        await ui.enter_text("D")
        ui.screen.lst.move_cursor(3)
        await ui.press("enter")
        await ui.enter_text("red")
        ui.screen.lst.move_cursor(4)
        await ui.press("enter")
        await ui.enter_text("#paper #Doc")
        t = T.get_type(ui.store, doc)
        assert (t.icon, t.color) == ("D", "red")
        assert T.own_default_tags(ui.store, doc) == ["doc", "paper"]
        # add a field -> field def screen opens
        await ui.press("a")
        await ui.enter_text("title")
        await ui.type("string")
        await ui.press("enter")
        assert ui.screen_name == "FieldDefScreen"
        ui.screen.lst.move_cursor(2)   # required
        await ui.press("enter")
        ui.screen.lst.move_cursor(3)   # default
        await ui.press("enter")
        await ui.enter_text("Untitled")
        ui.screen.lst.move_cursor(5)   # max
        await ui.press("enter")
        await ui.enter_text("20")
        d = [x for x in T.effective_type_fields(ui.store, inv) if x.name == "title"][0]
        assert d.required and d.default_value == "Untitled" and d.max_value == "20"
        ui.screen.lst.move_cursor(5)
        await ui.press("d", "d")
        assert T.effective_type_fields(ui.store, inv)[0].max_value is None
        await ui.press("q")
        assert ui.screen_name == "TypeEditorScreen"
        own = [r for r in ui.screen.rows if r.kind == "own"]
        assert [r.field.name for r in own] == ["title"]
    run_ui(store, s)
    assert ops.node_values(store, n) == {}   # default only applied to... nodes created later? no: new field


def test_override_inherited_field(store):
    doc = ops.create_type(store, "Doc")
    inv = ops.create_type(store, "Invoice", doc)
    ops.add_field_def(store, "type", doc, "title", "string")

    async def s(ui):
        await open_types(ui)
        await ui.press("j", "j", "e")
        assert ui.screen.type_id == inv
        rows = ui.screen.rows
        i = next(k for k, r in enumerate(rows) if r.kind == "inherited")
        ui.screen.lst.move_cursor(i)
        await ui.press("o")
        assert ui.screen_name == "FieldDefScreen"
        ui.screen.lst.move_cursor(0)
        await ui.press("enter")
        assert "fixed by the base type" in ui.status
        ui.screen.lst.move_cursor(2)
        await ui.press("enter")      # required on Invoice only
        eff_inv = T.effective_type_fields(ui.store, inv)[0]
        eff_doc = T.effective_type_fields(ui.store, doc)[0]
        assert eff_inv.required and not eff_doc.required
        await ui.press("q")
        i = next(k for k, r in enumerate(ui.screen.rows) if r.kind == "inherited")
        assert ui.screen.rows[i].override is not None
        ui.screen.lst.move_cursor(i)
        await ui.press("d", "d")
        assert "override removed" in ui.status
        assert not T.effective_type_fields(ui.store, inv)[0].required
    run_ui(store, s)


def test_field_kind_change_converts_or_refuses(store):
    t = ops.create_type(store, "T")
    d = ops.add_field_def(store, "type", t, "n", "string")
    a = ops.create_node(store, "a", type_id=t)
    ops.set_field_value(store, a, d, "12")

    async def s(ui):
        await open_types(ui)
        await ui.press("j", "e")
        i = next(k for k, r in enumerate(ui.screen.rows) if r.kind == "own")
        ui.screen.lst.move_cursor(i)
        await ui.press("enter")
        assert ui.screen_name == "FieldDefScreen"
        ui.screen.lst.move_cursor(1)
        await ui.press("enter")
        await ui.type("integer")
        await ui.press("enter")
        assert ops.node_values(ui.store, a) == {d: 12}
        ui.store.conn.execute("SELECT 1")
        ops.add_field_def(ui.store, "node", a, "x", "string")
        ui.screen.lst.move_cursor(1)
        await ui.press("enter")
        await ui.type("date")
        await ui.press("enter")
        assert "not a valid date" in ui.status
        assert ops.node_values(ui.store, a)[d] == 12
    run_ui(store, s)


def test_show_nodes_of_type(store):
    t = ops.create_type(store, "T")
    ops.create_node(store, "x", type_id=t)
    ops.create_node(store, "y")

    async def s(ui):
        await open_types(ui)
        await ui.press("j", "s")
        assert ui.screen_name == "SearchResultsScreen"
        assert [ui.store.index.get(i).name for i in ui.screen.items] == ["x"]
    run_ui(store, s)


def test_type_icon_shown_in_tree(store):
    t = ops.create_type(store, "T", icon="★", color="not-a-colour")
    ops.create_node(store, "x", type_id=t)

    async def s(ui):
        assert str(ui.app.tree_screen.tree.get_row(0)).strip().startswith("★ x")
    run_ui(store, s)
