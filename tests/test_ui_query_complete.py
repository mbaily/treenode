"""Completion should insert executable query tokens without changing nearby terms."""

from treenode.core import ops
from treenode.core.query import run_query
from treenode.ui.query_complete import candidates
from uihelp import run_ui


def test_query_completions(store):
    tid = ops.create_type(store, "Big Invoice")
    root = ops.create_node(store, "Work items")
    nid = ops.create_node(store, "Paid #accounting", type_id=tid, parent_id=root)
    ops.add_field_def(store, "node", nid, "Due Date", "date")
    for partial, full in [
        ('type:"Big I', 'type:"Big Invoice"'),
        ("under:work", 'under:"Work items"'),
        ("children:Work", 'children:"Work items"'),
        ("path:Paid", 'path:"Work items/Paid #accounting"'),
        ("#acc", "#accounting"),
        ("defined:due", 'defined:"Due Date"'),
        ("is:le", "is:leaf"),
        ("has:t", "has:tag"),
    ]:
        assert full in candidates(store, partial)
        assert nid in run_query(store, full)
    assert 'group:-"Due Date/month"' in candidates(store, "group:-du")
    assert candidates(store, "sort:-mo") == ["sort:-modified"]
    assert "child:(" in candidates(store, "chi")
    assert not candidates(store, "notes:du")


def test_query_tab_cycles_and_preserves_surrounding_terms(store):
    ops.create_node(store, "Clean #house")
    ops.create_node(store, "Plant #horticulture")
    ops.create_node(store, "Shop")

    async def scenario(ui):
        await ui.press("f")
        inp = ui.screen.query_one("#prompt-input")
        inp.value = "is:leaf (-#ho) sort:name"
        inp.cursor_position = inp.value.index(")")
        await ui.press("tab")
        assert inp.value == "is:leaf (-#horticulture) sort:name"
        await ui.press("tab")
        assert inp.value == "is:leaf (-#house) sort:name"
        await ui.press("shift+tab")
        assert inp.value == "is:leaf (-#horticulture) sort:name"
        await ui.press("escape", "colon")
        inp = ui.screen.query_one("#filter")
        inp.value = "search ?#hou"
        inp.cursor_position = len(inp.value)
        await ui.press("tab")
        assert inp.value == "search ?#house"
        await ui.press("enter")
        assert ui.screen.ids == [ui.node("Clean #house")]

    run_ui(store, scenario)
