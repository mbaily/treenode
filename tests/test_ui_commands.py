"""Command palette and `:` commands."""

import json

from treenode.core import ops
from treenode.core import typesys as T
from uihelp import run_ui


def seed(store):
    a = ops.create_node(store, "A #work")
    ops.create_node(store, "b", a)
    ops.create_node(store, "c #work", a)
    ops.create_node(store, "Z")
    ops.set_expanded_many(store, [a], True)


def test_palette_filters_and_completes(store):
    seed(store)

    async def s(ui):
        await ui.press("colon")
        assert ui.screen_name == "CommandPalette"
        await ui.type("tra")
        assert ui.screen.shown[0].name == "trash"
        await ui.press("enter")
        assert ui.screen_name == "TrashScreen"
        await ui.press("q", "colon")
        await ui.type("boo")
        await ui.press("tab")
        assert ui.screen.query_one("#filter").value == "bookmarks "
        await ui.press("escape")
        assert ui.screen_name == "TreeScreen"
    run_ui(store, s)


def test_unknown_command(store):
    async def s(ui):
        await ui.cmd("frobnicate now")
        # first word unknown -> highlighted best match is used only if any match
        assert ui.screen_name == "TreeScreen"
    run_ui(store, s)


def test_select_and_select_bang(store):
    seed(store)

    async def s(ui):
        await ui.cmd("select #work")
        assert {ui.store.index.get(i).name for i in ui.app.selection} == {"A #work", "c #work"}
        await ui.cmd("select! name:b")
        assert {ui.store.index.get(i).name for i in ui.app.selection} == {"b"}
        await ui.cmd("select type:nope")
        assert "no type named" in ui.status
    run_ui(store, s)


def test_search_results_screen(store):
    seed(store)

    async def s(ui):
        await ui.cmd("search #work")
        assert ui.screen_name == "SearchResultsScreen"
        assert len(ui.screen.items) == 2
        await ui.press("j", "enter")
        assert ui.screen_name == "TreeScreen"
        assert ui.cursor_name == "c #work"
        await ui.cmd("search #work")
        await ui.press("a")
        assert len(ui.app.selection) == 2
        await ui.press("S")
        await ui.enter_text("work items")
        assert ui.store.read("SELECT name, query FROM saved_search") == [
            {"name": "work items", "query": "#work"}]
    run_ui(store, s)


def test_search_save_command_validates(store):
    async def s(ui):
        await ui.cmd('search save urgent "#urgent -#done"')
        assert ui.store.read("SELECT query FROM saved_search") == [{"query": "#urgent -#done"}]
        await ui.cmd("search save bad type:missing")
        assert "no type" in ui.status
    run_ui(store, s)


def test_sort_command(store):
    p = ops.create_node(store, "P")
    for n in ["b", "a", "c"]:
        ops.create_node(store, n, p)

    async def s(ui):
        await ui.cmd("sort name")
        assert ui.children("P") == ["a", "b", "c"]
        await ui.cmd("sort name desc")
        assert ui.children("P") == ["c", "b", "a"]
        await ui.goto("P")
        ops.set_expanded(ui.store, ui.node("P"), True)
        ui.app.tree_screen.refresh_tree()
        await ui.press("j")         # on leaf child: sorts its parent's children
        await ui.cmd("sort name")
        assert ui.children("P") == ["a", "b", "c"]
    run_ui(store, s)


def test_new_with_type_and_type_command(store):
    seed(store)
    t = ops.create_type(store, "Task")

    async def s(ui):
        await ui.cmd("new Task")
        await ui.enter_text("do it")
        n = ui.node("do it")
        assert ui.store.get("node", n)["type_id"] == t
        assert ui.store.index.get(n).parent_id == ui.node("A #work")
        await ui.cmd("type Node")
        assert ui.store.get("node", n)["type_id"] == 1
        await ui.cmd("new Nope")
        assert "no type named" in ui.status
    run_ui(store, s)


def test_clone_shallow_and_yank_path(store):
    seed(store)

    async def s(ui):
        await ui.cmd("clone shallow")
        assert ui.children(None) == ["A #work", "A #work", "Z"]
        await ui.goto("b")
        await ui.cmd("yank path")
        assert ui.copied[-1] == "A #work/b"
        await ui.cmd("yank name")
        assert ui.copied[-1] == "b"
    run_ui(store, s)


def test_favourite_command(store):
    seed(store)

    async def s(ui):
        await ui.goto("Z")
        await ui.cmd("favourite")
        fav = ui.store.read("SELECT name FROM node WHERE favourite = 1")
        assert [r["name"] for r in fav] == ["Z"]
        await ui.cmd("favourite on")
        assert ui.store.scalar("SELECT COUNT(*) FROM node WHERE favourite = 1") == 1
        await ui.cmd("favourite off")
        assert ui.store.scalar("SELECT COUNT(*) FROM node WHERE favourite = 1") == 0
    run_ui(store, s)


def test_bookmark_and_bookmarks_screen(store):
    seed(store)

    async def s(ui):
        await ui.goto("c #work")
        await ui.cmd("bookmark Important")
        await ui.goto("Z")
        await ui.press("m", "a")
        await ui.cmd("bookmarks")
        assert ui.screen_name == "BookmarksScreen"
        assert [b["name"] for b in ui.screen.items] == ["Important", "Z"]
        await ui.press("J")
        assert [b["name"] for b in ui.screen.items] == ["Z", "Important"]
        await ui.press("r", "ctrl+u")
        await ui.enter_text("Imp")
        assert [b["name"] for b in ui.screen.items] == ["Z", "Imp"]
        await ui.press("enter")
        assert ui.screen_name == "TreeScreen" and ui.cursor_name == "c #work"
        await ui.cmd("bookmarks")
        await ui.press("d", "d")             # cursor starts on the first row (Z)
        assert [b["name"] for b in ui.screen.items] == ["Imp"]
    run_ui(store, s)


def test_export_import_commands(store, tmp_path):
    seed(store)
    out = tmp_path / "out.json"

    async def s(ui):
        await ui.cmd(f"export {out}")
        assert f"exported to {out}" in ui.status
        assert json.loads(out.read_text())["format"] == "treenode"
        z, b = ui.node("Z"), ui.node("b")
        await ui.goto("Z")
        await ui.cmd(f"import {out}")
        assert [ui.store.index.get(c).name for c in ui.store.index.children(z)] == ["A #work", "Z"]
        await ui.cmd(f"import {out} --top")
        assert ui.children(None).count("A #work") == 2
        await ui.cmd(f"import {tmp_path / 'missing.json'}")
        assert "No such file" in ui.status
        await ui.cmd("export bogus x.y")
        assert "usage" in ui.status or "cannot tell" in ui.status
        txt = tmp_path / "sub.txt"
        ui.app.tree_screen.goto(b, record=False)
        await ui.press("space")
        await ui.cmd(f"export txt {txt} --subtree")
        assert txt.read_text() == "b\n"
    run_ui(store, s)


def test_check_command(store):
    seed(store)

    async def s(ui):
        await ui.cmd("check")
        assert "no problems" in ui.status
        ui.store.conn.execute("UPDATE node SET position = 7 WHERE name = 'Z'")
        await ui.cmd("check")
        assert ui.screen_name == "CheckScreen"
        await ui.press("R")
        assert "repaired" in ui.status
        await ui.press("q")
        await ui.cmd("check")
        assert "no problems" in ui.status
    run_ui(store, s)


def test_undo_clear_and_undolist(store):
    async def s(ui):
        await ui.press("o")
        await ui.enter_text("one")
        await ui.press("o")
        await ui.enter_text("two")
        await ui.press("o")
        await ui.enter_text("three")
        await ui.cmd("undolist")
        assert ui.screen_name == "UndoHistoryScreen"
        labels = [g["label"] for g in ui.screen.items]
        assert labels == ["Create 'three'", "Create 'two'", "Create 'one'"]
        await ui.press("G", "enter")       # back to just after 'one'
        assert ui.children(None) == ["one"]
        await ui.press("g", "g", "enter")  # forward to the latest
        assert ui.children(None) == ["one", "two", "three"]
        await ui.press("q")
        await ui.cmd("undo clear")
        await ui.press("y")
        assert ui.store.undo_history() == []
    run_ui(store, s)


def test_black_theme_and_expand_collapse_commands(store):
    seed(store)

    async def s(ui):
        assert ui.app.theme == "treenode-black"
        assert ui.app.current_theme.background == "#000000"
        await ui.cmd("theme nord")
        assert "unknown command" in ui.status
        await ui.cmd("collapse")
        assert ui.visible() == ["A #work", "Z"]
        await ui.cmd("expand")
        assert len(ui.visible()) == 4
    run_ui(store, s)


def test_help_screen_lists_keys_and_commands(store):
    async def s(ui):
        await ui.press("f1")
        assert ui.screen_name == "HelpScreen"
        actions = [a for a in ui.screen.items if a]
        assert "delete" in actions and "select!" in actions
        await ui.press("q")
        assert ui.screen_name == "TreeScreen"
    run_ui(store, s)


def test_backup_command(tmp_path):
    from treenode.core.store import Store
    s0 = Store.open(tmp_path / "t.db")

    async def s(ui):
        await ui.cmd("backup")
        assert "backed up to" in ui.status
    run_ui(s0, s)
    assert list(tmp_path.glob("t.db.bak-*"))
    s0.close()


def test_quit_command(store):
    async def s(ui):
        await ui.cmd("q")
        await ui.settle()
        assert not ui.app.is_running or ui.app._exit_renderables is not None
    run_ui(store, s)


def test_empty_palette_enter_does_nothing(store):
    async def s(ui):
        await ui.press("colon", "enter")
        assert ui.app.is_running
        assert ui.screen_name == "TreeScreen"
        # Pressing up when already at row 0 (q) also shouldn't quit
        await ui.press("colon", "up", "enter")
        assert ui.app.is_running
        assert ui.screen_name == "TreeScreen"
    run_ui(store, s)


def test_palette_arrow_keys_then_enter_runs_highlighted(store):
    seed(store)

    async def s(ui):
        # Empty filter + arrow keys to highlight 'trash' + Enter -> opens TrashScreen
        await ui.press("colon")
        assert ui.screen_name == "CommandPalette"
        trash_idx = next(i for i, it in enumerate(ui.screen.shown) if it.name == "trash")
        for _ in range(trash_idx):
            await ui.press("down")
        await ui.press("enter")
        assert ui.screen_name == "TrashScreen"
        await ui.press("q")

        # Typing an exact command ('type') then arrowing down to 'types' + Enter -> opens TypeTreeScreen
        await ui.press("colon")
        await ui.type("type")
        assert [it.name for it in ui.screen.shown[:2]] == ["type", "types"]
        await ui.press("down", "enter")
        assert ui.screen_name == "TypeTreeScreen"
    run_ui(store, s)
