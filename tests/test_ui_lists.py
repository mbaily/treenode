"""Trash, tag browser, saved searches; read-only mode; config; clipboard."""

from treenode import clipboard
from treenode.core import ops
from treenode.core.store import Store
from uihelp import run_ui


def test_trash_restore_purge_empty(store):
    a = ops.create_node(store, "A")
    ops.create_node(store, "A1", a)
    b = ops.create_node(store, "B")
    c = ops.create_node(store, "C")
    ops.trash_nodes(store, [a, b])
    ops.trash_nodes(store, [c])

    async def s(ui):
        await ui.cmd("trash")
        assert ui.screen_name == "TrashScreen"
        assert [r["name"] for r in ui.screen.items] == ["C", "A", "B"]
        assert "(+1 below)" in str(ui.screen.lst.get_row(1))
        await ui.press("j", "R")            # restore batch with A and B
        assert [r["name"] for r in ui.screen.items] == ["C"]
        assert ui.children(None) == ["A", "B"]
        await ui.press("x", "y")            # purge C
        assert ui.screen.items == []
        assert c not in ui.store.index
        await ui.press("u")                 # undo purge
        assert [r["name"] for r in ui.screen.items] == ["C"]
        await ui.press("r")
        # C was trashed when it was the only top-level node: back to position 0
        assert ui.children(None) == ["C", "A", "B"]
        await ui.press("q")
        assert ui.visible() == ["C", "A", "B"]
    run_ui(store, s)


def test_empty_trash(store):
    for n in "xyz":
        ops.trash_nodes(store, [ops.create_node(store, n)])

    async def s(ui):
        await ui.cmd("trash")
        await ui.press("X", "n")
        assert len(ui.screen.items) == 3
        await ui.press("X", "y")
        assert ui.screen.items == []
        assert "purged 3" in ui.status
    run_ui(store, s)


def test_tag_browser_filter_open_rename_merge(store):
    ops.create_node(store, "a #work/x #home")
    ops.create_node(store, "b #work")
    ops.create_node(store, "c #other")

    async def s(ui):
        await ui.cmd("tags")
        assert ui.screen.items == ["home", "other", "work", "work/x"]
        await ui.press("slash")
        await ui.type("wor")
        assert ui.screen.items == ["work", "work/x"]
        await ui.press("enter")
        await ui.press("enter")             # open #work results
        assert ui.screen_name == "SearchResultsScreen"
        assert len(ui.screen.items) == 1
        await ui.press("q")
        await ui.press("r", "ctrl+u")
        await ui.enter_text("#job")
        assert ui.store.index.get(ui.store.index.roots()[1]).name == "b #job"
        assert ui.store.index.get(ui.store.index.roots()[0]).name == "a #job/x #home"
        await ui.press("slash", "ctrl+u")
        await ui.press("enter")
        idx = ui.screen.items.index("other")
        ui.screen.lst.move_cursor(idx)
        await ui.press("r", "ctrl+u")
        await ui.enter_text("home")
        assert "#home exists" in ui.status
        await ui.press("y")
        assert "merged" in ui.status
        assert "other" not in ui.screen.items
        await ui.press("s")
        assert len(ui.app.selection) >= 1
    run_ui(store, s)


def test_tag_browser_node_query_filter_and_help(store):
    task_t = ops.create_type(store, "Task")
    f_done = ops.add_field_def(store, "type", task_t, "completed", "checkbox")
    t1 = ops.create_node(store, "Open task #errand #shared", type_id=task_t)
    t2 = ops.create_node(store, "Done task #finished #shared", type_id=task_t)
    ops.set_field_value(store, t2, f_done, "true")
    ops.save_search(store, "Open", "completed=false")

    async def s(ui):
        # :tags with initial node query
        await ui.cmd("tags completed=false")
        assert ui.screen_name == "TagBrowserScreen"
        assert ui.screen.items == ["errand", "shared"]
        assert ui.screen.matched_count == 1

        # Enter opens composed query: #errand completed=false
        await ui.press("enter")
        assert ui.screen_name == "SearchResultsScreen"
        assert ui.screen.query_text == "#errand completed=false"
        assert ui.screen.items == [t1]
        await ui.press("q")

        # Select (s) on #shared selects only uncompleted matching node
        ui.screen.lst.move_cursor(1)
        await ui.press("s")
        assert ui.app.selection == {t1}

        # Save active filter directly with S
        await ui.press("S")
        await ui.enter_text("Uncompleted")
        assert "saved search 'Uncompleted'" in ui.status
        assert any(r["name"] == "Uncompleted" and r["query"] == "completed=false"
                   for r in ui.store.read("SELECT name, query FROM saved_search"))

        # Clear filter (c) restores all tags including #finished
        await ui.press("c")
        assert ui.screen.items == ["errand", "finished", "shared"]

        # Saved search filter (F)
        await ui.press("F")
        assert ui.screen_name == "PickerScreen"
        await ui.press("enter")
        assert ui.screen_name == "TagBrowserScreen"
        assert ui.screen.items == ["errand", "shared"]

        # Edit filter (f) with bad query keeps previous filter and flashes error
        await ui.press("f", "ctrl+u")
        await ui.enter_text("is:bogus")
        assert "unknown is:" in ui.status
        assert ui.screen.items == ["errand", "shared"]

        # F1 help includes Query syntax section
        await ui.press("f1")
        assert ui.screen_name == "HelpScreen"
        assert "Query syntax" in ui.screen.plain_text()
        assert "completed=false" in ui.screen.plain_text()
    run_ui(store, s)


def test_saved_searches_screen(store):
    ops.create_node(store, "a #x")
    ops.create_node(store, "b")

    async def s(ui):
        await ui.cmd("searches")
        assert ui.screen.items == []
        await ui.press("a")
        await ui.enter_text("xs")
        await ui.enter_text("#x")
        assert [r["name"] for r in ui.screen.items] == ["xs"]
        await ui.press("e", "ctrl+u")
        await ui.enter_text("name:b")
        assert ui.screen.items[0]["query"] == "name:b"
        await ui.press("r", "ctrl+u")
        await ui.enter_text("bees")
        await ui.press("enter")
        assert ui.screen_name == "SearchResultsScreen"
        assert [ui.store.index.get(i).name for i in ui.screen.items] == ["b"]
        await ui.press("q", "s")
        assert len(ui.app.selection) == 1
        await ui.press("e", "ctrl+u")
        await ui.enter_text("#1")
        assert "invalid tag" in ui.status
        await ui.press("d", "d")
        assert ui.screen.items == []
    run_ui(store, s)


def test_readonly_mode(tmp_path):
    p = tmp_path / "ro.db"
    s0 = Store.open(p)
    a = ops.create_node(s0, "A")
    ops.create_node(s0, "A1", a)
    s0.close()
    ro = Store.open(p, readonly=True)

    async def s(ui):
        assert "[RO]" in ui.screen.status.info
        await ui.press("o")
        await ui.enter_text("x")
        assert "read-only" in ui.status
        await ui.press("d", "d")
        assert "read-only" in ui.status
        await ui.press("u")
        assert "read-only" in ui.status
        await ui.press("l")                 # folding still works (in memory only)
        await ui.press("e")
        assert ui.screen_name == "DetailsScreen"
        await ui.press("q", "slash")
        await ui.enter_text("A1")
        assert ui.cursor_name == "A1"
    run_ui(ro, s)
    ro.close()


def test_keybinding_override(store):
    ops.create_node(store, "A")
    ops.create_node(store, "B")

    async def s(ui):
        await ui.press("d", "d")            # rebound: no longer deletes
        assert len(ui.store.index.roots()) == 2
        await ui.press("delete")
        assert ui.children(None) == ["B"]
        await ui.press("q")                 # q on lists: back; tree: unbound
        assert ui.screen_name == "TreeScreen"
    run_ui(store, s, config={"keybindings": {"tree.delete": ["delete"], "details.edit": ["x"]}})


def test_clipboard_paste_creates_nodes(store, monkeypatch):
    a = ops.create_node(store, "A")
    monkeypatch.setattr(clipboard, "paste", lambda: "one\n  two #t\nthree\n")

    async def s(ui):
        await ui.press("g", "p")
        assert ui.children("A") == ["one", "three"]
        assert ui.children("one") == ["two #t"]
        assert "pasted 2" in ui.status
        await ui.press("u")
        assert ui.children("A") == []
    run_ui(store, s)
    del a


def test_clipboard_paste_as_siblings_and_checkboxes(store, monkeypatch):
    p = ops.create_node(store, "Parent")
    a = ops.create_node(store, "A", p)
    b = ops.create_node(store, "B", p)
    ops.set_expanded(store, p, True)
    monkeypatch.setattr(clipboard, "paste", lambda: "[ ] one\n  [x] sub\n[C] two\n")

    async def s(ui):
        await ui.press("j")  # cursor on A
        await ui.press("g", "v")  # siblings below A
        assert ui.children("Parent") == ["A", "one", "two", "B"]
        assert ui.children("one") == ["sub"]
        one_id = store.index.children(p)[1]
        two_id = store.index.children(p)[2]
        sub_id = store.index.children(one_id)[0]
        assert ops.checkbox_states(store, one_id)[0][1] is False
        assert ops.checkbox_states(store, sub_id)[0][1] is True
        assert ops.checkbox_states(store, two_id)[0][1] == "cancelled"

        # Now paste above current node ('one')
        monkeypatch.setattr(clipboard, "paste", lambda: "above1\nabove2\n")
        await ui.press("g", "V")
        assert ui.children("Parent") == ["A", "above1", "above2", "one", "two", "B"]
        await ui.press("u")
        assert ui.children("Parent") == ["A", "one", "two", "B"]
    run_ui(store, s)
    del a, b


def test_clipboard_paste_error_shown(store, monkeypatch):
    def boom():
        raise clipboard.ClipboardError("no clipboard tool found")
    monkeypatch.setattr(clipboard, "paste", boom)

    async def s(ui):
        await ui.press("g", "p")
        assert "no clipboard tool" in ui.status
    run_ui(store, s)


def test_undo_restores_selection_safely(store):
    ops.create_node(store, "A")

    async def s(ui):
        await ui.press("o")
        await ui.enter_text("B")
        await ui.press("space")
        assert len(ui.app.selection) == 1
        await ui.press("u")                 # B disappears; selection pruned
        assert ui.app.selection == set()
        assert ui.visible() == ["A"]
    run_ui(store, s)


def test_many_nodes_scroll(store):
    for i in range(200):
        ops.create_node(store, f"n{i:03}")

    async def s(ui):
        await ui.press("G")
        assert ui.cursor_name == "n199"
        tree = ui.app.tree_screen.tree
        assert tree.scroll_offset.y > 0
        await ui.press("ctrl+u")
        assert ui.cursor_name < "n199"
        await ui.press("g", "g")
        assert tree.scroll_offset.y == 0
    run_ui(store, s, size=(80, 20))


def test_tui_results_refine_and_tags_pivot(store):
    t = ops.create_type(store, "Task")
    d = ops.add_field_def(store, "type", t, "completed", "checkbox")
    n1 = ops.create_node(store, "Open #work #urgent", type_id=t)
    n2 = ops.create_node(store, "Done #work #archived", type_id=t)
    ops.set_field_value(store, n2, d, True)
    ops.save_search(store, "Open", "completed=false")

    async def s(ui):
        await ui.cmd("search #work")
        assert ui.screen.SCREEN_NAME == "results"
        assert len(ui.screen.items) == 2

        # Press f to refine query in-place (pre-filled with '#work')
        await ui.press("f")
        await ui.enter_text(" completed=false")
        assert ui.screen.SCREEN_NAME == "results"
        assert ui.screen.items == [n1]

        # Press T to pivot to query-scoped Tags browser
        await ui.press("T")
        assert ui.screen.SCREEN_NAME == "tags"
        assert "urgent" in ui.screen.items
        assert "archived" not in ui.screen.items
        await ui.press("q")
        await ui.press("q")

        # From SavedSearchesScreen, press t to open Tags browser scoped to saved search
        await ui.cmd("searches")
        assert ui.screen.SCREEN_NAME == "searches"
        await ui.press("t")
        assert ui.screen.SCREEN_NAME == "tags"
        assert ui.screen.node_query == "completed=false"
        assert "urgent" in ui.screen.items
        assert "archived" not in ui.screen.items

    run_ui(store, s)


def test_saved_search_reorder_and_tree_filter_jump(store):
    p = ops.create_node(store, "Folder")
    ops.create_node(store, "One #a", p)
    ops.create_node(store, "Two #b", p)
    ops.save_search(store, "First", "?#a")
    ops.save_search(store, "Second", "#b")
    ops.save_search(store, "Third", "name:One")

    async def s(ui):
        # Leading '?' was stripped on save
        assert [r["query"] for r in ui.store.read("SELECT query FROM saved_search ORDER BY position, id")] == ["#a", "#b", "name:One"]

        await ui.cmd("searches")
        assert [r["name"] for r in ui.screen.items] == ["First", "Second", "Third"]
        # Move First down with J
        await ui.press("J")
        assert [r["name"] for r in ui.screen.items] == ["Second", "First", "Third"]
        # Move First back up with K
        await ui.press("K")
        assert [r["name"] for r in ui.screen.items] == ["First", "Second", "Third"]
        # Press f on First -> applies live Tree Filter and returns to TreeScreen
        await ui.press("f")
        assert ui.screen_name == "TreeScreen"
        assert ui.screen.node_source.filter_query == "#a"
        assert any("One #a" in v for v in ui.visible())
        assert not any("Two #b" in v for v in ui.visible())

        # From SearchResultsScreen, press F -> applies query as live Tree Filter
        await ui.cmd("search ?#b")
        assert ui.screen_name == "SearchResultsScreen"
        await ui.press("F")
        assert ui.screen_name == "TreeScreen"
        assert ui.screen.node_source.filter_query == "#b"
        assert any("Two #b" in v for v in ui.visible())
        assert not any("One #a" in v for v in ui.visible())

    run_ui(store, s)


def test_search_results_grouped_by_tagset(store):
    from treenode.core.query import run_query
    from treenode.ui.screens.lists import SearchResultsScreen
    a = ops.create_node(store, "Pay #bank #errand")
    b = ops.create_node(store, "Cash #bank")
    q = "(#bank OR #errand) group:tagset"

    async def s(ui):
        ui.app.push_screen(SearchResultsScreen(q, run_query(ui.store, q)))
        await ui.settle()
        assert ui.screen.items == [None, a, None, b]          # header rows carry no node
        rows = [str(ui.screen.lst.get_row(i)) for i in range(4)]
        assert rows[0].startswith("#bank #errand") and rows[2].startswith("#bank")
        await ui.press("enter")                                # on a header: nothing happens
        assert ui.screen_name == "SearchResultsScreen"
    run_ui(store, s)
