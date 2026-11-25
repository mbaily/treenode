"""Names that look like Rich/Textual markup must be shown literally."""

from treenode.core import ops
from uihelp import run_ui

NASTY = ["[/]", "[bold]x", "[red]boom[/red]", "a [link=x]b", "\\[esc]", "[@click=app.quit]q"]


def test_markup_like_names_everywhere(store):
    t = ops.create_type(store, "[b]Type")
    for n in NASTY:
        nid = ops.create_node(store, n, type_id=t)
        ops.add_field_def(store, "node", nid, "[f]", "string")

    async def s(ui):
        for _ in NASTY:
            await ui.press("e")                         # title contains the name
            assert ui.screen_name == "DetailsScreen"
            await ui.press("enter")                     # prompt; label is "Name:"
            await ui.press("escape", "q", "j")
        await ui.press("g", "g", "i")                   # rename prompt
        await ui.press("escape")
        await ui.cmd("new [b]Type")                     # label contains type name
        assert "[b]Type" in str(ui.screen.query_one("#prompt-label").render())
        await ui.press("escape")
        await ui.press("g", "h") if False else None
        await ui.press("g", "t", "j", "e")              # type editor title
        assert ui.screen_name == "TypeEditorScreen"
        await ui.press("q", "q")
        await ui.press("g", "g", "slash")
        await ui.enter_text("[/]")
        assert ui.cursor_name == "[/]"
        assert ui.app.is_running
    run_ui(store, s)


def test_hoist_title_with_markup(store):
    a = ops.create_node(store, "[/]")
    ops.create_node(store, "[red]", a)

    async def s(ui):
        await ui.press("g", "h")
        assert "[/]" in str(ui.screen.query_one("#title").render())
    run_ui(store, s)


def test_wide_and_long_names_render(store):
    ops.create_node(store, "日本語のノード名前 " * 10)
    ops.create_node(store, "emoji 🎉🎉🎉 " * 20)
    ops.create_node(store, "x" * 500)

    async def s(ui):
        tree = ui.app.tree_screen.tree
        for y in range(3):
            strip = tree.render_line(y)
            assert strip.cell_length == tree.scrollable_content_region.width
    run_ui(store, s, size=(40, 10))
