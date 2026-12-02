"""Assorted UI edge cases."""

from treenode.core import ops
from uihelp import run_ui


def test_nothing_to_undo_redo(store):
    async def s(ui):
        await ui.press("u")
        assert ui.status == "nothing to undo"
        await ui.press("ctrl+r")
        assert ui.status == "nothing to redo"
    run_ui(store, s)


def test_paste_after_cut_nodes_deleted(store):
    a = ops.create_node(store, "A")
    ops.create_node(store, "B")

    async def s(ui):
        await ui.press("x")                  # cut A
        ops.trash_nodes(ui.store, [a])
        ui.app.tree_screen.refresh_tree()
        await ui.press("p")
        assert "no longer exist" in ui.status
        assert ui.app.register is None
        await ui.press("p")
        assert "nothing cut or yanked" in ui.status
    run_ui(store, s)


def test_visual_mode_upwards_and_escape(store):
    for n in "abcde":
        ops.create_node(store, n)

    async def s(ui):
        await ui.press("G", "V", "k", "k")
        assert {ui.store.index.get(i).name for i in ui.app.selection} == {"c", "d", "e"}
        assert "VISUAL" in ui.screen.status.info
        await ui.press("j")
        assert {ui.store.index.get(i).name for i in ui.app.selection} == {"d", "e"}
        await ui.press("escape")             # leaves visual, keeps selection
        assert len(ui.app.selection) == 2
        assert "VISUAL" not in ui.screen.status.info
        await ui.press("escape")             # clears selection
        assert ui.app.selection == set()
    run_ui(store, s)


def test_visual_mode_extends_existing_selection(store):
    for n in "abcde":
        ops.create_node(store, n)

    async def s(ui):
        await ui.press("space")              # a selected; cursor b
        await ui.press("j", "j", "V", "j")   # d, e
        assert {ui.store.index.get(i).name for i in ui.app.selection} == {"a", "d", "e"}
    run_ui(store, s)


def test_row_fields_and_hidden_tags_config(store):
    n = ops.create_node(store, "Item")
    d = ops.add_field_def(store, "node", n, "price", "currency")
    ops.set_field_value(store, n, d, "12.5 USD")
    ops.add_manual_tags(store, [n], ["m"])

    async def s(ui):
        row = str(ui.app.tree_screen.tree.get_row(0))
        assert "price=12.5 USD" in row
        assert "#m" not in row
    run_ui(store, s, config={"tree": {"show_tags": False, "row_fields": ["Price"], "indent": 4}})


def test_indent_config(store):
    a = ops.create_node(store, "A")
    ops.create_node(store, "B", a)
    ops.set_expanded(store, a, True)

    async def s(ui):
        assert str(ui.app.tree_screen.tree.get_row(1)).startswith("    ")
    run_ui(store, s, config={"tree": {"show_tags": True, "row_fields": [], "indent": 4}})


def test_help_on_details_lists_its_keys(store):
    ops.create_node(store, "A")

    async def s(ui):
        await ui.press("e", "f1")
        assert ui.screen_name == "HelpScreen"
        assert "promote" in ui.screen.items and "add_field" in ui.screen.items
        await ui.press("q")
        assert ui.screen_name == "DetailsScreen"
    run_ui(store, s)


def test_help_incremental_search_and_repeat(store):
    async def s(ui):
        await ui.press("f1", "slash")
        await ui.type("UNDO")
        assert ui.screen.current == "undo"
        await ui.press("enter", "n")
        assert "clear undo history" in ui.screen.lst.get_row(ui.screen.lst.cursor).plain
        await ui.press("n")
        assert ui.screen.current == "undolist"
        await ui.press("n", "N")
        assert ui.screen.current == "undolist"

        await ui.press("slash")
        await ui.type(":CHECK")
        assert ui.screen.current == "check"
        await ui.type("xyz")
        assert ui.status == "no match: :CHECKxyz"
        await ui.press("escape")
        assert ui.screen_name == "HelpScreen"
        assert ui.screen.current == "undolist"
        await ui.press("n")
        assert ui.screen.current == "undo"
        assert ui.app.last_search is None
        await ui.press("q")
        assert ui.screen_name == "TreeScreen"
    run_ui(store, s)


def test_help_write_to_file(store, tmp_path):
    dest = tmp_path / "help.txt"
    missing = tmp_path / "no_such_dir" / "help.txt"

    async def s(ui):
        await ui.press("f1")
        assert ui.screen_name == "HelpScreen"

        # Escape cancels without writing
        await ui.press("w")
        await ui.type(str(dest))
        await ui.press("escape")
        assert not dest.exists()

        # Write help to a new file
        await ui.press("w")
        await ui.enter_text(str(dest))
        assert f"wrote help to {dest}" == ui.status
        assert ui.screen_name == "HelpScreen"
        text = dest.read_text(encoding="utf-8")
        assert "Keys for this screen (tree)" in text
        assert "Commands (press : )" in text
        assert ":help" in text
        assert text.endswith("\n")

        # Existing file asks before overwriting: 'n' preserves original
        dest.write_text("keep me", encoding="utf-8")
        await ui.press("w")
        await ui.enter_text(str(dest))
        assert f"Overwrite {dest}?" in ui.status
        await ui.press("n")
        assert dest.read_text(encoding="utf-8") == "keep me"

        # Confirming 'y' overwrites
        await ui.press("w")
        await ui.enter_text(str(dest))
        await ui.press("y")
        assert f"wrote help to {dest}" == ui.status
        assert "Keys for this screen (tree)" in dest.read_text(encoding="utf-8")

        # Bad path shows error in status bar instead of crashing
        await ui.press("w")
        await ui.enter_text(str(missing))
        assert ui.status
        assert not missing.exists()
    run_ui(store, s)


def test_datetime_field_round_trip(store):
    n = ops.create_node(store, "N")
    ops.add_field_def(store, "node", n, "at", "datetime")

    async def s(ui):
        await ui.press("e")
        i = next(k for k, r in enumerate(ui.screen.rows) if r.field is not None)
        ui.screen.lst.move_cursor(i)
        await ui.press("enter")
        await ui.enter_text("2026-03-04 05:06")
        assert "2026-03-04 05:06" in str(ui.screen.rows[i].text)
        await ui.press("enter")              # edit again: default shows local time
        assert ui.screen.query_one("#prompt-input").value == "2026-03-04 05:06"
        await ui.press("escape")
    run_ui(store, s)


def test_tag_browser_empty_and_rename_noop(store):
    async def s(ui):
        await ui.cmd("tags")
        assert ui.screen.items == []
        await ui.press("r", "enter")
        assert ui.screen_name == "TagBrowserScreen"
    run_ui(store, s)


def test_status_shows_selection_count_and_register(store):
    for n in "ab":
        ops.create_node(store, n)

    async def s(ui):
        await ui.press("space", "space")
        assert "2 selected" in ui.screen.status.info
        await ui.press("x")
        assert "cut: 2" in ui.screen.status.info
    run_ui(store, s)


def test_yank_then_delete_source_then_paste_errors(store):
    a = ops.create_node(store, "A")
    ops.create_node(store, "B")

    async def s(ui):
        await ui.press("Y")
        ops.trash_nodes(ui.store, [a])
        ui.screen.refresh_tree()
        assert ui.visible() == ["B"]
        await ui.press("p")
        assert "no longer exist" in ui.status
    run_ui(store, s)


def test_jump_list_back_forward_skips_deleted(store):
    for n in "abc":
        ops.create_node(store, n)

    async def s(ui):
        await ui.press("slash")
        await ui.enter_text("b")
        await ui.press("slash")
        await ui.enter_text("c")
        await ui.press("ctrl+o")
        assert ui.cursor_name == "b"
        await ui.press("ctrl+o")
        assert ui.cursor_name == "a"
        await ui.press("tab")
        assert ui.cursor_name == "b"
        ops.trash_nodes(ui.store, [ui.node("b")])
        ui.app.tree_screen.refresh_tree()
        await ui.press("g", "g", "tab")
        assert ui.cursor_name == "c"
    run_ui(store, s)


def test_tiny_terminal_sizes(store):
    a = ops.create_node(store, "A rather long node name #with #tags")
    ops.create_node(store, "child", a)
    ops.set_expanded(store, a, True)

    async def s(ui):
        for keys in (["e"], ["q", "g", "t"], ["q", "f1"], ["q", "colon"], ["escape", "ctrl+p"],
                     ["escape", "slash"], ["escape"]):
            await ui.press(*keys)
        assert ui.screen_name == "TreeScreen"
    for size in [(10, 4), (20, 6), (1, 1)]:
        run_ui(store, s, size=size)


def test_mouse_click_moves_cursor(store):
    for n in "abcde":
        ops.create_node(store, n)

    async def s(ui):
        tree = ui.app.tree_screen.tree
        await ui.pilot.click(tree, offset=(3, 3))
        await ui.settle()
        assert ui.cursor_name == "d"
        await ui.pilot.click(tree, offset=(3, 20))   # below the last row: no change
        await ui.settle()
        assert ui.cursor_name == "d"
    run_ui(store, s)


def test_details_link_to_trashed_node(store):
    a = ops.create_node(store, "A")
    b = ops.create_node(store, "B")
    d = ops.add_field_def(store, "node", a, "see", "node_link")
    ops.set_field_value(store, a, d, str(b))
    ops.trash_nodes(store, [b])

    async def s(ui):
        await ui.press("e")
        row = next(r for r in ui.screen.rows if r.field is not None)
        assert "(in trash)" in str(row.text)
        ui.screen.lst.move_cursor(ui.screen.rows.index(row))
        await ui.press("g", "d")
        assert "not in the tree" in ui.status
    run_ui(store, s)


def test_undo_survives_app_restart(tmp_path):
    from treenode.core.store import Store
    p = tmp_path / "persist.db"

    async def first(ui):
        await ui.press("o")
        await ui.enter_text("Keep")
        await ui.press("o")
        await ui.enter_text("Drop")

    s1 = Store.open(p)
    run_ui(s1, first)
    s1.close()

    async def second(ui):
        assert ui.visible() == ["Keep", "Drop"]
        await ui.press("u")
        assert ui.visible() == ["Keep"]
        assert "undid: Create 'Drop'" in ui.status

    s2 = Store.open(p)
    run_ui(s2, second)
    s2.close()


def test_hoist_ends_visual_mode(store):
    a = ops.create_node(store, "A")
    for n in "xyz":
        ops.create_node(store, n, a)
    ops.create_node(store, "B")

    async def s(ui):
        await ui.press("V", "g", "h")
        assert ui.screen.visual_anchor is None
        before = set(ui.app.selection)
        await ui.press("j", "j")
        assert ui.app.selection == before
    run_ui(store, s)


def test_selection_remembers_order():
    from treenode.ui.selection import OrderedIdSet
    s = OrderedIdSet()
    s.add(5)
    s.update([2, 9, 5])
    assert list(s) == [5, 2, 9]
    s.symmetric_difference_update({2, 7})
    assert list(s) == [5, 9, 7]
    s.intersection_update({7, 5})
    assert list(s) == [5, 7]
    assert list(s | {1}) == [5, 7, 1] and 5 in s and len(s) == 2
    s.discard(5)
    s.discard(42)
    assert list(s) == [7]


def test_move_two_selected_first_into_second(store):
    """M with two selected: the first one selected moves into the other;
    s swaps, enter moves, p picks a destination for both, esc cancels."""
    a = ops.create_node(store, "A")
    ops.create_node(store, "A kid", a)
    ops.create_node(store, "B")
    ops.create_node(store, "C")

    async def s(ui):
        await ui.goto("C")
        await ui.press("space")              # C first …
        await ui.goto("B")
        await ui.press("space")              # … then B
        await ui.press("M")
        assert "Move C ⇄ into B" in ui.status
        await ui.press("escape")
        assert ui.children(None) == ["A", "B", "C"] and "cancelled" in ui.status
        await ui.press("M", "s")             # swap: B into C
        assert "Move B ⇄ into C" in ui.status
        await ui.press("enter")
        assert ui.children(None) == ["A", "C"] and ui.children("C") == ["B"]
        assert ui.cursor_name == "B" and "1 selected" not in ui.status
        await ui.press("u")
        assert ui.children(None) == ["A", "B", "C"]

        # into its own child is refused until swapped
        await ui.goto("A")
        await ui.press("l")                  # expand A
        await ui.press("space")              # A first
        await ui.goto("A kid")
        await ui.press("space")
        await ui.press("M")
        assert "can't" in ui.status
        await ui.press("enter")              # nothing happens, still asking
        assert "Move A ⇄ into A kid" in ui.status and ui.children("A") == ["A kid"]
        await ui.press("escape")

        # p: the picker moves both
        await ui.press("M", "p")
        assert ui.screen_name == "PickerScreen"
        await ui.type("C")
        await ui.press("enter")
        assert ui.children(None) == ["B", "C"] and ui.children("C") == ["A"]
    run_ui(store, s)
