"""Details screen: fields, tags, notes, links, promote."""

from decimal import Decimal

from treenode.core import ops
from treenode.core.fields import Money
from uihelp import run_ui


def field_row(ui, name):
    for i, r in enumerate(ui.screen.rows):
        if r.field is not None and r.field.name == name:
            return i
    raise AssertionError(name)


async def to_field(ui, name):
    ui.screen.lst.move_cursor(field_row(ui, name))
    await ui.settle()


def vals(store, nid):
    v = ops.node_values(store, nid)
    return {d.name: v.get(d.id) for d in ops.node_fields(store, nid)}


def test_details_shows_and_edits_name(store):
    n = ops.create_node(store, "Thing #tagged", notes="line1\nline2")

    async def s(ui):
        await ui.press("e")
        assert ui.screen_name == "DetailsScreen"
        kinds = [r.kind for r in ui.screen.rows]
        assert kinds[:8] == ["name", "type", "path", "tags", "favourite", "created", "modified", "notes"]
        await ui.press("enter", "ctrl+u")
        await ui.enter_text("Renamed")
        assert ui.store.index.get(n).name == "Renamed"
        assert "Renamed" in str(ui.screen.query_one("#title").render())
        await ui.press("q")
        assert ui.screen_name == "TreeScreen"
        assert ui.visible() == ["Renamed"]
    run_ui(store, s)


def test_details_toggles_favourite(store):
    n = ops.create_node(store, "Todos")

    async def s(ui):
        await ui.press("e")
        await ui.press("asterisk")
        assert ui.store.get("node", n)["favourite"] == 1
        row = next(r for r in ui.screen.rows if r.kind == "favourite")
        assert "yes" in str(row.text)
        ui.screen.lst.move_cursor(ui.screen.rows.index(row))
        await ui.press("enter")
        assert ui.store.get("node", n)["favourite"] == 0
        await ui.press("u")
        assert ui.store.get("node", n)["favourite"] == 1
    run_ui(store, s)


def test_add_adhoc_fields_of_each_kind(store):
    n = ops.create_node(store, "N")

    async def s(ui):
        await ui.press("e")

        async def add(name, kind, value_keys):
            await ui.press("a")
            await ui.enter_text(name)
            assert ui.screen_name == "PickerScreen"
            await ui.type(kind)
            await ui.press("enter")
            if value_keys is not None:
                await value_keys()

        async def typed(text):
            async def f():
                await ui.enter_text(text)
            return f

        await add("count", "integer", await typed("1,234"))
        await add("price", "currency", await typed("9.50 usd"))
        await add("when", "date", await typed("2026-01-02"))
        await add("ok", "boolean", None)        # boolean toggles immediately
        await add("ratio", "float", await typed("0.5"))
        await add("site", "url", await typed("https://example.com"))
        await add("label", "string", await typed("hello #fromfield"))
        v = vals(ui.store, n)
        assert v["count"] == 1234
        assert v["price"] == Money(Decimal("9.50"), "USD")
        assert str(v["when"]) == "2026-01-02"
        assert v["ok"] is True
        assert v["ratio"] == 0.5
        assert v["site"] == "https://example.com"
        assert "fromfield" in ops.effective_tags(ui.store, n)
        # toggle boolean back
        await to_field(ui, "ok")
        await ui.press("enter")
        assert vals(ui.store, n)["ok"] is False
        # open url
        await to_field(ui, "site")
        await ui.press("g", "x")
        assert ui.opened == ["https://example.com"]
    run_ui(store, s)


def test_invalid_value_shows_error_and_keeps_old(store):
    n = ops.create_node(store, "N")
    d = ops.add_field_def(store, "node", n, "count", "integer", min_value="0")
    ops.set_field_value(store, n, d, "5")

    async def s(ui):
        await ui.press("e")
        await to_field(ui, "count")
        await ui.press("enter", "ctrl+u")
        await ui.enter_text("abc")
        assert "not a valid integer" in ui.status
        await ui.press("enter", "ctrl+u")
        await ui.enter_text("-1")
        assert "must be ≥ 0" in ui.status
        assert vals(ui.store, n)["count"] == 5
        await ui.press("enter", "ctrl+u")
        await ui.enter_text("")             # empty clears (not required)
        assert vals(ui.store, n)["count"] is None
    run_ui(store, s)


def test_clear_required_is_refused(store):
    t = ops.create_type(store, "T")
    d = ops.add_field_def(store, "type", t, "must", "string", required=True)
    n = ops.create_node(store, "N", type_id=t)
    ops.set_field_value(store, n, d, "x")

    async def s(ui):
        await ui.press("e")
        await to_field(ui, "must")
        await ui.press("d", "d")
        assert "required" in ui.status
        assert vals(ui.store, n)["must"] == "x"
    run_ui(store, s)


def test_enum_and_link_fields_use_pickers(store):
    a = ops.create_node(store, "Alpha")
    b = ops.create_node(store, "Beta")
    e = ops.add_field_def(store, "node", a, "size", "enum", enum_values=["small", "large"])
    ln = ops.add_field_def(store, "node", a, "see", "node_link")

    async def s(ui):
        await ui.press("e")
        await to_field(ui, "size")
        await ui.press("enter")
        assert ui.screen_name == "PickerScreen"
        await ui.type("lar")
        await ui.press("enter")
        assert vals(ui.store, a)["size"] == "large"
        await to_field(ui, "see")
        await ui.press("enter")
        names = [i.name for i in ui.screen.items]
        assert "Alpha" not in names       # cannot link to itself
        await ui.type("bet")
        await ui.press("enter")
        assert vals(ui.store, a)["see"] == b
        await to_field(ui, "see")
        await ui.press("g", "d")          # follow link
        assert ui.screen_name == "TreeScreen"
        assert ui.cursor_name == "Beta"
    run_ui(store, s)


def test_text_field_and_notes_use_editor(store):
    n = ops.create_node(store, "N")
    ops.add_field_def(store, "node", n, "body", "text")
    calls = []

    def editor(text):
        calls.append(text)
        return text + "edited\nmore"

    async def s(ui):
        await ui.press("e")
        await to_field(ui, "body")
        await ui.press("enter")
        assert vals(ui.store, n)["body"] == "edited\nmore"
        await ui.press("E")
        assert ui.store.get("node", n)["notes"] == "edited\nmore"
        notes_rows = [r for r in ui.screen.rows if r.kind == "notes"]
        assert len(notes_rows) == 2
    run_ui(store, s, editor=editor)
    assert calls == ["", ""]


def test_editor_cancel_returns_none(store):
    n = ops.create_node(store, "N", notes="keep")

    async def s(ui):
        await ui.press("E")
        assert ui.store.get("node", n)["notes"] == "keep"
    run_ui(store, s, editor=lambda t: None)


def test_delete_and_promote_adhoc(store):
    t = ops.create_type(store, "T")
    n = ops.create_node(store, "N", type_id=t)
    m = ops.create_node(store, "M", type_id=t)
    d = ops.add_field_def(store, "node", n, "qty", "integer")
    d2 = ops.add_field_def(store, "node", m, "qty", "string")
    ops.set_field_value(store, n, d, "3")
    ops.set_field_value(store, m, d2, "7")
    ops.add_field_def(store, "node", n, "junk", "string")

    async def s(ui):
        await ui.press("e")
        await to_field(ui, "junk")
        await ui.press("D", "y")
        assert "junk" not in vals(ui.store, n)
        await to_field(ui, "qty")
        await ui.press("P")
        assert ui.screen_name == "PickerScreen"
        await ui.type("T")
        await ui.press("enter")
        assert "is now a field of T" in ui.status
        assert vals(ui.store, m) == {"qty": 7}
        row = ui.screen.rows[field_row(ui, "qty")]
        assert not row.field.is_adhoc
        await ui.press("D")
        assert "comes from the type" in ui.status
    run_ui(store, s)


def test_change_type_from_details_and_required_marker(store):
    t = ops.create_type(store, "Doc")
    ops.add_field_def(store, "type", t, "title", "string", required=True)
    n = ops.create_node(store, "N")

    async def s(ui):
        await ui.press("e", "T")
        await ui.type("doc")
        await ui.press("enter")
        assert ui.store.get("node", n)["type_id"] == t
        texts = [str(r.text) for r in ui.screen.rows]
        assert any("required!" in x for x in texts)
        await ui.press("q")
        assert ui.visible() == ["N"]
        label = str(ui.app.tree_screen.tree.get_row(0))
        assert "!" in label
    run_ui(store, s)


def test_details_tags_row_and_undo(store):
    n = ops.create_node(store, "N #p")

    async def s(ui):
        await ui.press("e")
        ui.screen.lst.move_cursor(3)
        await ui.press("enter")
        await ui.enter_text("#m")
        assert ops.effective_tags(ui.store, n) == {"p": {"parsed"}, "m": {"manual"}}
        await ui.press("u")
        assert ops.effective_tags(ui.store, n) == {"p": {"parsed"}}
        await ui.press("ctrl+r")
        assert "m" in ops.effective_tags(ui.store, n)
    run_ui(store, s)


def test_rollups_shown(store):
    p = ops.create_node(store, "P")
    for v in ("2", "3"):
        c = ops.create_node(store, "c" + v, p)
        d = ops.add_field_def(store, "node", c, "hours", "float", rollup="sum")
        ops.set_field_value(store, c, d, v)

    async def s(ui):
        await ui.press("e")
        texts = [str(r.text) for r in ui.screen.rows if r.kind == "rollup"]
        assert texts and "5" in texts[0] and "sum(hours)" in texts[0]
    run_ui(store, s)


def test_details_closes_if_node_trashed_by_undo(store):
    async def s(ui):
        await ui.press("o")
        await ui.enter_text("N")
        await ui.press("e", "u")   # undo the creation while on its details
        assert ui.screen_name == "TreeScreen"
        assert ui.visible() == []
    run_ui(store, s)


def test_ctrl_g_edits_whole_node_in_editor(store):
    n = ops.create_node(store, "Old #a", notes="n")
    d = ops.add_field_def(store, "node", n, "where", "string")
    seen = []

    def editor(text):
        seen.append(text)
        if len(seen) == 1:   # first attempt: invalid tag -> editor reopens with error
            return text.replace("Name: Old #a", "Name: New #b").replace("Tags: ", "Tags: #1")
        assert text.startswith("# ERROR: invalid tag")
        assert "Name: New #b" in text   # previous edits kept
        return text.replace("Tags: #1", "Tags: #m").replace("@@@ field: where\n", "@@@ field: where\nhere\n")

    async def s(ui):
        await ui.press("e", "ctrl+g")
        assert ui.store.index.get(n).name == "New #b"
        assert vals(ui.store, n)["where"] == "here"
        assert "m" in ops.effective_tags(ui.store, n)
        assert "saved" in ui.status
        assert "New #b" in str(ui.screen.query_one("#title").render())
        await ui.press("u")                # one undo step reverts it all
        assert ui.store.index.get(n).name == "Old #a"
        assert vals(ui.store, n)["where"] is None
    run_ui(store, s, editor=editor)
    assert len(seen) == 2
    del d


def test_ctrl_g_cancel_and_from_tree(store):
    n = ops.create_node(store, "Keep")

    async def s(ui):
        await ui.press("ctrl+g")           # from the tree; editor returns unchanged
        assert ui.status == "no changes"
        assert ui.store.index.get(n).name == "Keep"
    run_ui(store, s, editor=lambda t: t)

    async def s2(ui):
        await ui.press("ctrl+g")
        assert ui.visible() == ["Renamed"]
    run_ui(store, s2, editor=lambda t: t.replace("Name: Keep", "Name: Renamed"))
