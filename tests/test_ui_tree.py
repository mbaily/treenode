"""Tree screen behaviour, driven through real key presses."""

from treenode.core import ops
from uihelp import run_ui


def seed(store):
    """A(A1, A2(A2a)), B, C — all expanded."""
    a = ops.create_node(store, "A")
    ops.create_node(store, "A1", a)
    a2 = ops.create_node(store, "A2", a)
    ops.create_node(store, "A2a", a2)
    ops.create_node(store, "B")
    ops.create_node(store, "C")
    ops.set_expanded_many(store, [a, a2], True)


def test_create_on_empty_and_siblings_children(store):
    async def s(ui):
        assert ui.visible() == []
        await ui.press("o")
        await ui.enter_text("First")
        await ui.press("a")
        await ui.enter_text("Kid")
        await ui.press("O")
        await ui.enter_text("Above kid")
        await ui.press("o")
        await ui.enter_text("Second kid")
        assert ui.visible() == ["First", "  Above kid", "  Second kid", "  Kid"]
        assert ui.cursor_name == "Second kid"
        await ui.press("o")
        await ui.press("escape")  # cancelled add: nothing created
        assert len(ui.store.index.entries) == 4
        assert ui.status == "cancelled"
    run_ui(store, s)


def test_rename_and_undo_redo(store):
    seed(store)

    async def s(ui):
        await ui.press("i")
        await ui.press("ctrl+u")  # clear input line
        await ui.enter_text("Alpha")
        assert ui.visible()[0] == "Alpha"
        await ui.press("u")
        assert ui.visible()[0] == "A"
        assert "undid" in ui.status
        await ui.press("ctrl+r")
        assert ui.visible()[0] == "Alpha"
    run_ui(store, s)


def test_navigation_fold_and_parent(store):
    seed(store)

    async def s(ui):
        assert ui.visible() == ["A", "  A1", "  A2", "    A2a", "B", "C"]
        await ui.press("G")
        assert ui.cursor_name == "C"
        await ui.press("g", "g")
        assert ui.cursor_name == "A"
        await ui.press("j", "j", "j")
        assert ui.cursor_name == "A2a"
        await ui.press("h")  # go to parent
        assert ui.cursor_name == "A2"
        await ui.press("h")  # again, collapsing nothing
        assert ui.cursor_name == "A" and len(ui.visible()) == 6
        await ui.press("h")  # top level: stays
        assert ui.cursor_name == "A"
        await ui.press("j", "j", "j", "left")  # A2a (leaf): left goes to the parent
        assert ui.cursor_name == "A2"
        await ui.press("left")  # expanded: left collapses
        assert ui.visible() == ["A", "  A1", "  A2", "B", "C"]
        await ui.press("l")  # expand
        await ui.press("l")  # go to first child
        assert ui.cursor_name == "A2a"
        await ui.press("g", "g", "z", "a")
        assert ui.visible() == ["A", "B", "C"]
        await ui.press("z", "R")
        assert len(ui.visible()) == 6
        await ui.press("j", "j", "j", "z", "M")
        assert ui.visible() == ["A", "B", "C"]
        assert ui.cursor_name == "A"
    run_ui(store, s)


def test_fold_state_persists_and_is_not_undoable(store):
    seed(store)

    async def s(ui):
        await ui.press("z", "c")
        assert ui.store.get("node", ui.node("A"))["expanded"] == 0
        n = len(ui.store.undo_history())
        await ui.press("z", "o")
        assert len(ui.store.undo_history()) == n
    run_ui(store, s)


def test_delete_single_and_subtree_without_confirm(store):
    seed(store)

    async def s(ui):
        await ui.goto("B")
        await ui.press("d", "d")  # single leaf: no confirmation
        assert ui.visible() == ["A", "  A1", "  A2", "    A2a", "C"]
        assert ui.cursor_name == "C"
        await ui.goto("A")
        await ui.press("d", "d")  # subtree: also deletes immediately without confirm
        assert ui.visible() == ["C"]
        assert "deleted 4 nodes to trash" in ui.status
        await ui.press("u")
        assert ui.visible()[0] == "A"
    run_ui(store, s)


def test_selection_space_visual_and_bulk_delete(store):
    seed(store)

    async def s(ui):
        await ui.press("space")             # A selected, cursor -> A1
        assert ui.cursor_name == "A1"
        await ui.press("space", "space")    # A1, A2 -> cursor A2a
        sel = {ui.store.index.get(i).name for i in ui.app.selection}
        assert sel == {"A", "A1", "A2"}
        await ui.press("escape")
        assert ui.app.selection == set()
        await ui.goto("A1")
        await ui.press("V", "j", "j", "V")
        assert {ui.store.index.get(i).name for i in ui.app.selection} == {"A1", "A2", "A2a"}
        await ui.press("j", "j", "j", "space")   # add C (cursor on C)
        assert len(ui.app.selection) == 4
        await ui.press("d", "d")
        assert ui.visible() == ["A", "B"]
        assert ui.app.selection == set()
    run_ui(store, s)


def test_add_node_link_between_selected_nodes(store):
    left = ops.create_node(store, "Left")
    right = ops.create_node(store, "Right")
    source = ops.create_node(store, "Source", left)
    target = ops.create_node(store, "Target", right)
    ops.create_node(store, "Other")

    async def s(ui):
        await ui.goto("Target")
        await ui.press("space")
        await ui.goto("Source")
        await ui.press("space")
        await ui.goto("Other")
        await ui.press("g", "L")
        assert ui.cursor_name == "Other"
        assert ui.screen_name == "NodeLinkScreen"
        title = ui.screen.query_one("#title")
        assert title.render().plain.startswith("Add node link")
        assert title.region.width == ui.screen.size.width
        assert ui.screen.status.region.y == ui.screen.size.height - 1
        direction = ui.screen.query_one("#link-direction")
        name = ui.screen.query_one("#link-field-name")
        source_value = ui.screen.query_one("#link-source")
        target_value = ui.screen.query_one("#link-target")
        assert name.region.x == source_value.region.x == target_value.region.x
        assert target_value.region.y == source_value.region.bottom + 1

        def shown_nodes():
            return source_value.render().plain, target_value.render().plain

        assert shown_nodes() == ("Target", "Source")

        await ui.press("enter")
        assert "Enter a link field name" in ui.status
        await ui.type("Project steps")
        assert name.value == "Project steps"
        assert shown_nodes() == ("Target", "Source")
        await ui.press("tab", "p")
        assert direction.has_focus
        assert shown_nodes() == ("Right / Target", "Left / Source")
        await ui.press("s")
        assert shown_nodes() == ("Left / Source", "Right / Target")
        await ui.press("p")
        assert direction.has_focus
        assert shown_nodes() == ("Source", "Target")
        assert name.value == "Project steps"

        await ui.press("enter")
        assert ui.screen_name == "TreeScreen"
        field, = ops.node_fields(store, source)
        assert (field.name, field.kind.value) == ("Project steps", "node_link")
        assert ops.node_values(store, source)[field.id] == target
        assert ops.node_fields(store, target) == []
        assert ui.cursor_name == "Other"

        await ui.press("u")
        assert ops.node_fields(store, source) == []
        await ui.press("ctrl+r")
        assert ops.node_values(store, source)[field.id] == target

        await ui.press("g", "L")
        await ui.enter_text("Reverse")
        reverse, = ops.node_fields(store, target)
        assert ops.node_values(store, target)[reverse.id] == source

    run_ui(store, s)


def test_add_bidirectional_node_link_from_tree(store):
    source = ops.create_node(store, "Source")
    target = ops.create_node(store, "Target")

    async def s(ui):
        await ui.press("space", "space", "g", "L")
        checkbox = ui.screen.query_one("#link-bidirectional")
        assert not checkbox.value
        await ui.type("Related book")
        assert ui.screen.query_one("#link-field-name").value == "Related book"
        assert not checkbox.value
        await ui.press("tab", "b")
        assert checkbox.value
        assert ui.screen.query_one("#link-direction").has_focus
        await ui.press("s", "tab", "space")
        assert checkbox.has_focus and not checkbox.value
        await ui.press("b", "enter")
        assert ui.screen_name == "TreeScreen"

        source_link, = ops.node_fields(store, source)
        target_link, = ops.node_fields(store, target)
        assert source_link.name == "Related book_back"
        assert target_link.name == "Related book"
        assert source_link.kind.value == target_link.kind.value == "node_link"
        assert ops.node_values(store, source) == {source_link.id: target}
        assert ops.node_values(store, target) == {target_link.id: source}

        await ui.press("u")
        assert ops.node_fields(store, source) == ops.node_fields(store, target) == []
        await ui.press("ctrl+r")
        assert ops.node_values(store, source) == {source_link.id: target}
        assert ops.node_values(store, target) == {target_link.id: source}

    run_ui(store, s)


def test_add_node_link_requires_two_selected_nodes_and_can_cancel(store):
    nodes = [ops.create_node(store, name) for name in ("A", "B", "C")]

    async def s(ui):
        for marks in ((), ("space",), ("space", "space", "space")):
            await ui.press(*marks, "g", "L")
            assert ui.screen_name == "TreeScreen"
            assert "select exactly two" in ui.status
            await ui.press("escape", "g", "g")

        await ui.press("space", "space", "g", "L")
        assert ui.screen_name == "NodeLinkScreen"
        await ui.type("Related")
        await ui.press("escape")
        assert ui.screen_name == "TreeScreen"
        assert all(ops.node_fields(store, node) == [] for node in nodes)

    run_ui(store, s)


def test_follow_single_node_link_from_tree_and_jump_back(store):
    base = ops.create_type(store, "Base")
    subtype = ops.create_type(store, "Subtype", base)
    link = ops.add_field_def(store, "type", base, "Reference", "node_link")
    source = ops.create_node(store, "Source", type_id=subtype)
    folder = ops.create_node(store, "Folder")
    target = ops.create_node(store, "Target", folder)
    other = ops.create_node(store, "Other")
    ops.add_field_def(store, "node", source, "Empty link", "node_link")
    ops.set_field_value(store, source, link, target)

    async def s(ui):
        await ui.goto("Other")
        await ui.press("space")
        await ui.goto("Source")
        assert "  Target" not in ui.visible()
        await ui.press("g", "d")
        assert ui.screen_name == "TreeScreen"
        assert ui.cursor_name == "Target"
        assert ui.app.selection == {other}

        await ui.press("g", "d")
        assert "no link fields with a value" in ui.status
        await ui.press("ctrl+o")
        assert ui.cursor_name == "Source"

    run_ui(store, s)


def test_follow_node_link_picker_shows_paths_and_unavailable_targets(store):
    source = ops.create_node(store, "Source")
    folder = ops.create_node(store, "Folder")
    target = ops.create_node(store, "Target", folder)
    old_target = ops.create_node(store, "Old target")
    current_link = ops.add_field_def(store, "node", source, "Current", "node_link")
    old_link = ops.add_field_def(store, "node", source, "Old", "node_link")
    ops.set_field_value(store, source, current_link, target)
    ops.set_field_value(store, source, old_link, old_target)
    ops.trash_nodes(store, [old_target])

    async def s(ui):
        await ui.press("g", "d")
        assert ui.screen_name == "PickerScreen"
        assert [(item.name, item.path) for item in ui.screen.items] == [
            ("Current", "Folder / Target"), ("Old", f"#{old_target} (unavailable)"),
        ]
        await ui.press("escape")
        assert ui.cursor_name == "Source"

        await ui.press("g", "d")
        await ui.enter_text("Old")
        assert ui.cursor_name == "Source"
        assert "node is not in the tree" in ui.status

        await ui.press("g", "d")
        await ui.enter_text("Current")
        assert ui.cursor_name == "Target"

    run_ui(store, s)


def test_visual_mode_single_d_deletes(store):
    seed(store)

    async def s(ui):
        # Single leaf node in visual mode: one 'd' deletes immediately without confirm
        await ui.goto("C")
        await ui.press("V", "d")
        assert ui.visible() == ["A", "  A1", "  A2", "    A2a", "B"]
        assert ui.screen.visual_anchor is None
        assert ui.app.selection == set()
        assert ui.app.register is not None and ui.app.register[0] == "deleted"

        # Multiple nodes in visual mode: one 'd' deletes immediately without confirm
        await ui.goto("A1")
        await ui.press("V", "j", "j", "d")
        assert ui.visible() == ["A", "B"]
        assert ui.screen.visual_anchor is None
        assert ui.app.selection == set()

        # After leaving visual mode with Escape (selection still active), single 'd' is a prefix
        await ui.goto("A")
        await ui.press("V", "j", "escape", "d")
        assert ui.status == "d …"
        assert ui.visible() == ["A", "B"]
        await ui.press("d")
        assert ui.visible() == []
    run_ui(store, s)


def test_visual_mode_single_d_respects_custom_keybindings(store):
    ops.create_node(store, "One")
    ops.create_node(store, "Two")

    async def s_rebound(ui):
        await ui.press("V", "d")
        assert ui.visible() == ["One", "Two"]
        assert ui.screen.visual_anchor is not None

    run_ui(store, s_rebound, config={"keybindings": {"tree.delete": ["D"]}})

    async def s_extra(ui):
        await ui.press("V", "d")
        assert ui.visible() == ["Two"]
        assert ui.screen.visual_anchor is None

    run_ui(store, s_extra, config={"keybindings": {"tree.delete": ["d d", "delete"]}})


def test_select_subtree_all_invert(store):
    seed(store)

    async def s(ui):
        await ui.press("*")
        assert len(ui.app.selection) == 4
        await ui.press("g", "i")
        assert {ui.store.index.get(i).name for i in ui.app.selection} == {"B", "C"}
        await ui.press("g", "a")
        assert len(ui.app.selection) == 6
    run_ui(store, s)


def test_cut_paste_moves_selection(store):
    seed(store)

    async def s(ui):
        await ui.goto("B")
        await ui.press("space", "space")    # B and C
        await ui.press("x")
        assert "cut 2 nodes" in ui.status
        await ui.goto("A1")
        await ui.press("g", "P")            # as children of A1
        assert ui.children("A1") == ["B", "C"]
        assert ui.children(None) == ["A"]
        assert ui.app.register is None
        await ui.press("u")
        assert ui.children(None) == ["A", "B", "C"]
    run_ui(store, s)


def test_cut_paste_sibling_position(store):
    seed(store)

    async def s(ui):
        await ui.goto("C")
        await ui.press("x")
        await ui.goto("A1")
        await ui.press("p")                 # sibling below A1
        assert ui.children("A") == ["A1", "C", "A2"]
        await ui.goto("B")
        await ui.press("x")
        await ui.goto("A1")
        await ui.press("P")                 # sibling above A1
        assert ui.children("A") == ["B", "A1", "C", "A2"]
    run_ui(store, s)


def test_delete_then_paste_restores_from_trash_and_preserves_id(store):
    seed(store)

    async def s(ui):
        c_id = next(i for i in ui.store.index.walk() if ui.store.index.get(i).name == "C")
        await ui.goto("C")
        await ui.press("d", "d")
        assert ui.children(None) == ["A", "B"]
        assert len(ops.trash_items(ui.store)) == 1
        assert "deleted: 1" in ui.screen.status.info

        # Paste as sibling after A1 -> removed from trash, same ID preserved
        await ui.goto("A1")
        await ui.press("p")
        assert ui.children("A") == ["A1", "C", "A2"]
        assert ops.trash_items(ui.store) == []
        assert ui.app.register is None
        assert ui.screen.cursor == c_id

        # Undo paste -> back in trash; undo delete -> back at top level
        await ui.press("u")
        assert len(ops.trash_items(ui.store)) == 1
        assert ui.children("A") == ["A1", "A2"]
        await ui.press("u")
        assert ui.children(None) == ["A", "B", "C"]
        assert ops.trash_items(ui.store) == []
    run_ui(store, s)


def test_delete_register_stale_after_undo(store):
    seed(store)

    async def s(ui):
        await ui.goto("C")
        await ui.press("d", "d")
        await ui.press("u")                 # C is live again, no longer in trash
        await ui.goto("B")
        await ui.press("p")
        assert "no longer in trash" in ui.status
        assert ui.app.register is None
    run_ui(store, s)


def test_cut_into_own_subtree_errors(store):
    seed(store)

    async def s(ui):
        await ui.press("x")                 # cut A
        await ui.goto("A2a")
        await ui.press("p")
        assert "cannot move" in ui.status
        assert ui.children(None) == ["A", "B", "C"]
    run_ui(store, s)


def test_yank_paste_clones_and_copies_text(store):
    seed(store)

    async def s(ui):
        await ui.goto("A2")
        await ui.press("y")                 # lowercase y is unbound
        assert ui.copied == []
        assert ui.app.register is None
        await ui.press("Y")
        assert ui.copied == ["A2\n  A2a\n"]
        await ui.goto("C")
        await ui.press("g", "P")            # clone as child of C
        assert ui.children("C") == ["A2"]
        await ui.goto("C")
        await ui.press("P")                 # clone as sibling above C (yank register persists)
        assert ui.children(None) == ["A", "B", "A2", "C"]
        assert len([i for i in ui.store.index.walk() if ui.store.index.get(i).name == "A2"]) == 3
    run_ui(store, s)


def test_move_up_down_indent_outdent(store):
    seed(store)

    async def s(ui):
        await ui.goto("C")
        await ui.press("K")
        assert ui.children(None) == ["A", "C", "B"]
        assert ui.cursor_name == "C"
        await ui.press("J", "J")
        assert ui.children(None) == ["A", "B", "C"]
        assert "can't move" in ui.status
        await ui.press(">")
        assert ui.children("B") == ["C"]
        await ui.press("<")
        assert ui.children(None) == ["A", "B", "C"]
    run_ui(store, s)


def test_move_to_picker(store):
    seed(store)

    async def s(ui):
        await ui.goto("C")
        await ui.press("M")
        assert ui.screen_name == "PickerScreen"
        await ui.type("a2a")
        await ui.press("enter")
        assert ui.screen_name == "TreeScreen"
        assert ui.children("A2a") == ["C"]
        await ui.press("M")
        await ui.type("top")
        await ui.press("enter")
        assert ui.children(None) == ["A", "B", "C"]
    run_ui(store, s)


def test_move_to_excludes_own_subtree(store):
    seed(store)

    async def s(ui):
        await ui.press("M")
        names = [it.name for it in ui.screen.items]
        assert "A1" not in names and "A2a" not in names and "B" in names
        await ui.press("escape")
    run_ui(store, s)


def test_incremental_search_and_n_N(store):
    seed(store)

    async def s(ui):
        await ui.press("slash")
        await ui.type("a2")
        assert ui.cursor_name == "A2"       # moved while typing
        await ui.type("a")
        assert ui.cursor_name == "A2a"
        await ui.press("enter")
        await ui.press("slash")
        await ui.type("zzz")
        assert "no match" in ui.status
        await ui.press("escape")
        assert ui.cursor_name == "A2a"      # escape restores
        await ui.press("g", "g", "slash")
        await ui.enter_text("a")
        assert ui.cursor_name == "A"
        await ui.press("n")
        assert ui.cursor_name == "A1"
        await ui.press("n", "n", "n")
        assert ui.cursor_name == "A"        # wraps
        await ui.press("N")
        assert ui.cursor_name == "A2a"
    run_ui(store, s)


def test_search_reveals_collapsed(store):
    seed(store)

    async def s(ui):
        await ui.press("z", "M")
        await ui.press("slash")
        await ui.enter_text("A2a")
        assert ui.cursor_name == "A2a"
        assert "    A2a" in ui.visible()
    run_ui(store, s)


def test_backward_search(store):
    seed(store)

    async def s(ui):
        await ui.press("G", "question_mark")
        await ui.enter_text("a")
        assert ui.cursor_name == "A2a"
    run_ui(store, s)


def test_fuzzy_finder(store):
    seed(store)

    async def s(ui):
        await ui.press("ctrl+p")
        assert ui.screen.fuzzy
        await ui.type("aa2")
        assert ui.screen.shown[0].name in ("A2", "A2a")
        await ui.type("a")
        await ui.press("enter")
        assert ui.cursor_name == "A2a"
        await ui.press("ctrl+o")
        assert ui.cursor_name == "A"
        await ui.press("tab")
        assert ui.cursor_name == "A2a"
    run_ui(store, s)


def test_picker_toggle_fuzzy_and_navigation(store):
    seed(store)

    async def s(ui):
        await ui.press("M")
        assert not ui.screen.fuzzy
        await ui.press("ctrl+f")
        assert ui.screen.fuzzy
        await ui.press("down", "down", "up")
        assert ui.screen.results.cursor == 1
        await ui.press("escape")
        assert ui.screen_name == "TreeScreen"
    run_ui(store, s)


def test_fuzzy_finder_mouse_click_and_enter(store):
    seed(store)

    async def s(ui):
        # Clicking a match in #results immediately chooses and jumps to it
        await ui.press("ctrl+p")
        await ui.type("a2")
        target = ui.screen.shown[1].name
        await ui.pilot.click("#results", offset=(2, 1))
        await ui.pilot.pause()
        assert ui.screen_name == "TreeScreen"
        assert ui.cursor_name == target

        # Clicking empty space in #results must not steal focus or break Enter
        await ui.press("ctrl+p")
        await ui.type("a2a")
        await ui.pilot.click("#results", offset=(2, 10))
        await ui.pilot.pause()
        assert ui.screen_name == "PickerScreen"
        await ui.press("enter")
        assert ui.screen_name == "TreeScreen"
        assert ui.cursor_name == "A2a"
    run_ui(store, s)


def test_prompt_bar_keeps_focus_on_list_click_and_double_click_opens(store):
    seed(store)
    b_id = next(i for i in store.index.walk() if store.index.get(i).name == "B")
    ops.set_bookmark(store, b_id, letter="b", name="JumpB")

    async def s(ui):
        # Open PromptBar ('o' add sibling), click the tree list, keep typing + Enter
        await ui.press("o")
        await ui.type("New")
        await ui.pilot.click("#tree", offset=(2, 0))
        await ui.pilot.pause()
        await ui.type("Node")
        await ui.press("enter")
        assert ui.cursor_name == "NewNode"

        # Double-clicking a bookmark row activates it and jumps to that node
        await ui.press(":")
        await ui.type("bookmarks")
        await ui.press("enter")
        assert ui.screen_name == "BookmarksScreen"
        await ui.pilot.click("#list", offset=(2, 0), times=2)
        await ui.pilot.pause()
        assert ui.screen_name == "TreeScreen"
        assert ui.cursor_name == "B"
    run_ui(store, s)


def test_hoist_unhoist(store):
    seed(store)

    async def s(ui):
        await ui.press("g", "h")
        assert ui.visible() == ["A1", "A2", "  A2a"]
        assert "A" in str(ui.screen.query_one("#title").render())
        await ui.press("o")
        await ui.enter_text("New")
        assert ui.children("A") == ["A1", "New", "A2"]
        await ui.press("g", "u")
        assert ui.visible()[0] == "A"
        assert ui.cursor_name == "A"
        await ui.goto("B")
        await ui.press("g", "h")
        assert "no children" in ui.status
    run_ui(store, s)


def test_outdent_stays_inside_hoist(store):
    # found by the UI fuzzer: outdenting a hoisted node's child moved it out of view
    seed(store)

    async def s(ui):
        await ui.press("g", "h")
        await ui.press("less_than_sign")
        assert "hoisted" in ui.status
        assert ui.children("A") == ["A1", "A2"]
        assert ui.cursor_name == "A1"
        await ui.goto("A2a")
        await ui.press("less_than_sign")
        assert ui.children("A") == ["A1", "A2", "A2a"]
    run_ui(store, s)


def test_search_respects_hoist(store):
    seed(store)
    ops.create_node(store, "B2", store.index.roots()[1])

    async def s(ui):
        await ui.press("g", "h", "slash")
        await ui.type("b")
        assert "no match" in ui.status
        await ui.press("escape")
    run_ui(store, s)


def test_marks_and_jumps(store):
    seed(store)

    async def s(ui):
        await ui.goto("A2a")
        await ui.press("m", "q")
        assert "mark 'q' set" in ui.status
        await ui.press("g", "g", "apostrophe", "q")
        assert ui.cursor_name == "A2a"
        await ui.press("apostrophe", "z")
        assert "not set" in ui.status
        await ui.press("ctrl+o")
        assert ui.cursor_name == "A"
    run_ui(store, s)


def test_edit_tags_single_and_multi(store):
    seed(store)

    async def s(ui):
        await ui.press("number_sign")
        await ui.enter_text("#Foo bar")
        assert ops.effective_tags(ui.store, ui.node("A")) == {"foo": {"manual"}, "bar": {"manual"}}
        await ui.press("number_sign", "ctrl+u")
        await ui.enter_text("#bar")
        assert ops.effective_tags(ui.store, ui.node("A")) == {"bar": {"manual"}}
        assert ui.store.undo() == "Edit tags"
        await ui.goto("B")
        await ui.press("space", "space")
        await ui.press("number_sign")
        await ui.enter_text("x -bar")
        assert set(ops.effective_tags(ui.store, ui.node("B"))) == {"x"}
        await ui.press("number_sign")
        await ui.enter_text("#1")
        assert "invalid tag" in ui.status
    run_ui(store, s)


def test_change_type_picker(store):
    seed(store)
    t = ops.create_type(store, "Task")

    async def s(ui):
        await ui.press("space", "space", "T")
        await ui.type("task")
        await ui.press("enter")
        assert ui.store.get("node", ui.node("A"))["type_id"] == t
        assert ui.store.get("node", ui.node("A1"))["type_id"] == t
        assert "type set to Task" in ui.status
    run_ui(store, s)


def test_edit_notes_via_editor(store):
    seed(store)
    seen = []

    def editor(text):
        seen.append(text)
        return "new notes #fromeditor"

    async def s(ui):
        await ui.press("E")
        assert ui.store.get("node", ui.node("A"))["notes"] == "new notes #fromeditor"
        assert "fromeditor" in ops.effective_tags(ui.store, ui.node("A"))
    run_ui(store, s, editor=editor)
    assert seen == [""]


def test_operations_on_empty_tree_are_harmless(store):
    async def s(ui):
        for keys in (["d", "d"], ["x"], ["Y"], ["p"], ["P"], ["g", "P"], ["J"], ["greater_than_sign"], ["i"], ["e"],
                     ["z", "a"], ["space"], ["V"], ["asterisk"], ["T"], ["M"], ["E"], ["g", "h"]):
            await ui.press(*keys)
            if ui.screen_name != "TreeScreen":
                await ui.press("escape")
        assert ui.screen_name == "TreeScreen"
    run_ui(store, s)


def test_unknown_key_and_prefix_reset(store):
    seed(store)

    async def s(ui):
        await ui.press("g")
        assert "g …" in ui.status
        await ui.press("j")        # 'g j' is not bound: falls back to 'j'
        assert ui.cursor_name == "A1"
        await ui.press("d", "j")   # 'd j' not bound: j still moves
        assert ui.cursor_name == "A2"
    run_ui(store, s)


def test_vim_marks_set_jump_and_persist(store):
    seed(store)

    async def s(ui):
        await ui.goto("A2a")
        await ui.press("m", "a")
        await ui.goto("C")
        await ui.press("m", "b")
        await ui.press("z", "M", "g", "g")      # fold everything: A2a hidden
        await ui.press("apostrophe", "a")
        assert ui.cursor_name == "A2a"          # revealed
        await ui.press("grave_accent", "b")
        assert ui.cursor_name == "C"
        await ui.goto("B")
        await ui.press("m", "a")                # re-setting a mark moves it
        await ui.press("g", "g", "apostrophe", "a")
        assert ui.cursor_name == "B"
    run_ui(store, s)
    assert [r["letter"] for r in store.read("SELECT letter FROM bookmark ORDER BY letter")] == ["a", "b"]


def test_tui_add_child_typed_and_delete_field_picker(store):
    todo = ops.create_type(store, "Todo")
    ops.set_type_child_type(store, todo, todo)
    ops.add_field_def(store, "type", todo, "Completed", "checkbox",
                      default_value="false", allow_cancelled=True)
    vote = ops.create_node(store, "Vote", type_id=todo)
    t1 = ops.create_node(store, "Item 1", vote)  # inherits Todo
    t2 = ops.create_node(store, "Item 2", vote)  # inherits Todo
    ops.add_field_def(store, "node", t1, "extra", "string")
    ops.add_field_def(store, "node", t2, "extra", "string")
    ops.set_expanded(store, vote, True)

    async def s(ui):
        # Press 'A' on Vote (Todo) -> pick 'Node' -> create plain note without checkbox
        await ui.goto("Vote")
        await ui.press("A")
        assert ui.screen_name == "PickerScreen"
        await ui.enter_text("Node")
        await ui.enter_text("Plain note")
        assert ui.cursor_name == "Plain note"
        note_id = ui.screen.cursor
        assert ui.store.get("node", note_id)["type_id"] == 1
        assert ops.node_fields(ui.store, note_id) == []

        # Select Item 1 and Item 2 -> press 'd f' -> pick 'extra' -> confirm -> deleted from both
        await ui.goto("Item 1")
        await ui.press("space", "space")
        await ui.press("d", "f")
        assert ui.screen_name == "PickerScreen"
        await ui.enter_text("extra")
        await ui.press("y")
        assert ops.adhoc_field_names(ui.store, [t1, t2]) == []
        assert "deleted field 'extra' from 2 node(s)" in ui.status

        # 'T' -> Node on Item 1 & Item 2 (both unchecked Completed=false) drops Completed cleanly
        await ui.press("T")
        assert ui.screen_name == "PickerScreen"
        await ui.enter_text("Node")
        assert ops.node_fields(ui.store, t1) == []
        assert ops.node_fields(ui.store, t2) == []

    run_ui(store, s)


def test_incomplete_item_shortcuts(store):
    task_type = ops.create_type(store, "Task")
    completed = ops.add_field_def(store, "type", task_type, "Completed", "checkbox")
    project = ops.create_node(store, "Project")
    first = ops.create_node(store, "Unset", project, type_id=task_type)
    second = ops.create_node(store, "Unchecked", project, type_id=task_type)
    checked = ops.create_node(store, "Checked", project, type_id=task_type)
    ops.set_field_value(store, second, completed, False)
    ops.set_field_value(store, checked, completed, True)
    ops.set_expanded_many(store, [project], True)
    ops.create_node(store, "Unrelated")

    async def s(ui):
        await ui.press("g", "o")
        assert ui.visible() == ["Project", "  Unset", "  Unchecked"]

        await ui.press("g", "O")
        assert ui.screen_name == "SearchResultsScreen"
        assert ui.screen.ids == [first, second]
        await ui.press("q")
        assert ui.visible() == ["Project", "  Unset", "  Unchecked"]

        await ui.press("g", "o")
        assert ui.visible() == ["Project", "  Unset", "  Unchecked", "  Checked", "Unrelated"]

    run_ui(store, s)


def test_tui_live_hierarchical_tree_filter(store):
    t = ops.create_type(store, "Task")
    d = ops.add_field_def(store, "type", t, "completed", "checkbox", default_value="false")
    proj = ops.create_node(store, "Project")
    sub = ops.create_node(store, "Sub", proj)
    n1 = ops.create_node(store, "Alpha #urgent", sub, type_id=t)
    n2 = ops.create_node(store, "Beta #urgent", sub, type_id=t)
    ops.set_field_value(store, n2, d, True)
    ops.create_node(store, "Unrelated")

    async def s(ui):
        # 1. Live filter via 'f' with leading '?' stripped automatically
        await ui.press("f")
        await ui.type("?#urgent completed=false")
        # Live preview immediately filters tree while keeping ancestors for context
        vis_live = [line.strip() for line in ui.visible()]
        assert any("Project" in v for v in vis_live)
        assert any("Sub" in v for v in vis_live)
        assert any("Alpha #urgent" in v for v in vis_live)
        assert not any("Unrelated" in v for v in vis_live)
        assert not any("Beta #urgent" in v for v in vis_live)
        await ui.press("enter")
        assert ui.screen.node_source.filter_query == "#urgent completed=false"
        assert "[filter: #urgent completed=false" in str(ui.screen.query_one("#title").render())

        # 2. Live recompute when mutating a filtered node (check off Alpha -> 0 matches)
        ops.set_field_value(ui.store, n1, d, True)
        ui.screen.refresh_tree()
        assert ui.screen.node_source.filter_matches == set()

        # Restore n1 unchecked and test sort: flat filter mode via :filter
        ops.set_field_value(ui.store, n1, d, False)
        await ui.cmd("filter ?#urgent sort:name")
        assert ui.screen.node_source.filter_sorted is True
        vis_sorted = [line.strip() for line in ui.visible()]
        assert len(vis_sorted) == 2
        assert "Alpha #urgent" in vis_sorted[0]
        assert "Beta #urgent" in vis_sorted[1]

        # 3. Pressing Escape clears active filter (when selection & visual empty)
        await ui.press("escape")
        assert not ui.screen.node_source.filter_active
        assert any("Unrelated" in v for v in ui.visible())

        # 4. :filter and :unfilter commands + Escape cancel while typing restores previous filter
        await ui.cmd("filter #urgent")
        assert ui.screen.node_source.filter_query == "#urgent"
        await ui.press("f")
        await ui.type("Unrelated")
        await ui.press("escape")
        assert ui.screen.node_source.filter_query == "#urgent"
        await ui.cmd("unfilter")
        assert not ui.screen.node_source.filter_active

    run_ui(store, s)
