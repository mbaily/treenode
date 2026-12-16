"""Drive Planner and shortcut workflows through the Textual keymaps."""

from treenode.core import ops, planner
from treenode.io import import_text
from uihelp import run_ui


def test_favourite_lists_and_pinned_searches(store):
    empty = ops.create_node(store, "Shopping")
    ops.set_node_favourite(store, empty, True)
    archived = ops.create_node(store, "Archive")
    ops.set_node_favourite(store, archived, True)
    ops.trash_nodes(store, [archived])
    search = ops.save_search(store, "To buy", "Milk")

    async def scenario(ui):
        await ui.press("g", "f")
        assert [it.value for it in ui.screen.shown] == [empty]
        await ui.press("enter", "o")
        await ui.enter_text("Milk")
        assert ui.children("Shopping") == ["Milk"]
        await ui.press("g", "u")
        await ui.cmd("searches")
        await ui.press("p", "v")
        assert store.get("saved_search", search)["view_mode"] == "tree"
        assert store.get("saved_search", search)["pinned"]
        await ui.press("q", "g", "F", "enter")
        assert ui.screen.node_source.filter_query == "Milk"
        await ui.cmd("pinned")
        await ui.press("enter")
        assert not ui.screen.node_source.filter_active
        await ui.cmd("searches")
        await ui.press("v", "q", "g", "F", "enter")
        assert ui.screen.ids == [ui.node("Milk")]
        ops.rename_node(store, ui.node("Milk"), "Coffee")
        replacement = ops.create_node(store, "Milk 2")
        ui.screen.reload()
        assert ui.screen.ids == [replacement]

    run_ui(store, scenario)


def test_planner_profile_setup_groups_and_session(store):
    root, = import_text(store, "txt", "Shopping #shop\n  [ ] Milk\n  [ ] Bread")
    milk, _ = store.index.children(root)

    async def scenario(ui):
        await ui.press("g", "r", "P", "a")
        await ui.enter_text("Work")
        pid = ui.screen.pid
        assert pid != 1
        await ui.press("c", "a")
        await ui.enter_text("Grocery")
        await ui.enter_text("shop")
        await ui.press("enter")
        assert planner.load_planner_contexts(store, pid)[0].tags == ("shop",)
        assert not planner.load_planner_contexts(store, 1)
        await ui.press("p")
        assert planner.load_planner_contexts(store, pid)[0].pinned
        await ui.press("j", "j", "j", "j", "enter")
        assert planner.load_planner_config(store, pid).match_mode == "all"
        await ui.press("j")
        assert ui.screen.current == ("display_mode", "All matching groups")
        await ui.press("enter")
        assert ui.screen.current == ("display_mode", "Optimised stops")
        assert planner.load_planner_config(store, pid).display_mode == "optimised"
        assert planner.load_planner_config(store, 1).display_mode == "all"
        await ui.press("q", "j", "j")
        assert ui.screen.current.group.parent_id == root
        await ui.press("enter")
        assert "Milk" in ui.screen.lst.get_row(2).plain
        await ui.press("enter", "j", "p")
        assert ui.screen.session.paused_nodes == (milk,)
        await ui.press("u", "x")
        assert ui.screen.plan.dismissed[0].node_id == milk
        await ui.press("u", "space")
        assert ops.checkbox_states(store, milk)[-1][1] is True
        await ui.press("u", "g", "g", "V")
        assert ui.screen.session.visits
        await ui.press("N", "y")
        assert not ui.screen.session.visits
        await ui.press("q")
        await ui.cmd("planner Work")
        assert ui.screen.pid == pid

    run_ui(store, scenario)


def test_planner_steps_and_flexible_assignment(store):
    ops.save_planner_context(store, "Home", ["home"])
    ops.save_planner_context(store, "Office", ["office"])
    ops.set_planner_config(store, {"flexible_tags": ["fuel"]})
    chain, _ = import_text(store, "txt", "[ ] Pickup #home -> deliver #office\nPetrol #fuel")

    async def scenario(ui):
        await ui.cmd("planner")
        screen = ui.screen

        def select(name):
            screen.lst.move_cursor(next(i for i, r in enumerate(screen.items)
                                        if r and r.item and name in r.item.display_name))

        select("(2/2)")
        await ui.press("space")
        assert "previous step" in ui.status
        select("(1/2)")
        await ui.press("space")
        assert screen.session.legs_done == {chain: 1}
        select("(2/2)")
        await ui.press("space")
        assert not screen.session.legs_done
        assert ops.checkbox_states(store, chain)[-1][1] is True
        await ui.press("u")
        assert screen.session.legs_done == {chain: 1}
        assert ops.checkbox_states(store, chain)[-1][1] is False
        select("Petrol")
        await ui.press("a")
        await ui.enter_text("Garage")
        assert any(stop.name == "Garage" for stop in screen.plan.stops)

    run_ui(store, scenario)
