"""Targeted TUI regression tests and static screen/keymap invariant checks."""

import copy

from treenode.config import DEFAULTS, Config
from treenode.core import ops
from treenode.core.store import Store
from treenode.ui.keymap import TREE_DESCRIPTIONS, TREE_KEYS
from treenode.ui.screens.details import DetailsScreen
from treenode.ui.screens.lists import (
    BookmarksScreen,
    CheckScreen,
    EventLogScreen,
    HelpScreen,
    SavedSearchesScreen,
    SearchResultsScreen,
    TagBrowserScreen,
    TrashScreen,
    UndoHistoryScreen,
)
from treenode.ui.screens.markdown import MarkdownScreen
from treenode.ui.screens.picker import COMMANDS
from treenode.ui.screens.spreadsheet import SpreadsheetScreen
from treenode.ui.screens.tree import TreeScreen
from treenode.ui.screens.types import FieldDefScreen, TypeEditorScreen, TypeTreeScreen
from treenode.ui.screens.versioning import (
    DbSnapshotsScreen,
    DiffScreen,
    NodeBranchesScreen,
    NodeSnapshotsScreen,
)
from uihelp import run_ui


ALL_SCREENS = [
    TreeScreen,
    DetailsScreen,
    HelpScreen,
    TrashScreen,
    TagBrowserScreen,
    BookmarksScreen,
    SavedSearchesScreen,
    SearchResultsScreen,
    UndoHistoryScreen,
    EventLogScreen,
    CheckScreen,
    TypeTreeScreen,
    TypeEditorScreen,
    FieldDefScreen,
    DiffScreen,
    NodeBranchesScreen,
    NodeSnapshotsScreen,
    DbSnapshotsScreen,
    MarkdownScreen,
    SpreadsheetScreen,
]


def test_all_screens_keymaps_and_commands_consistent():
    """Every screen KEYMAP action must have a handler, no duplicate keys, no
    prefix collisions; every COMMANDS entry must match a TreeScreen.cmd_* method."""
    for cls in ALL_SCREENS:
        seen: dict[tuple[str, ...], str] = {}
        for act, seqs in cls.KEYMAP.items():
            assert hasattr(cls, f"do_{act}"), f"Missing handler {cls.__name__}.do_{act}"
            for seq in seqs:
                toks = tuple(seq.split())
                assert toks not in seen, f"Duplicate key {seq!r} in {cls.__name__}: {seen[toks]} & {act}"
                seen[toks] = act
        all_toks = list(seen)
        for a in all_toks:
            for b in all_toks:
                if len(a) < len(b) and b[:len(a)] == a:
                    raise AssertionError(
                        f"Prefix collision in {cls.__name__}: {a} ({seen[a]}) shadows {b} ({seen[b]})"
                    )

    cmd_names = {c.name for c in COMMANDS}
    for name in cmd_names:
        attr = "cmd_" + name.replace("!", "_bang")
        assert hasattr(TreeScreen, attr), f"Missing TreeScreen.{attr} for :{name}"
    for attr in dir(TreeScreen):
        if attr.startswith("cmd_"):
            cname = attr[4:].replace("_bang", "!")
            assert cname in cmd_names, f"Undocumented TreeScreen.{attr} (:{cname} not in COMMANDS)"
    for act in TREE_KEYS:
        assert act in TREE_DESCRIPTIONS, f"Missing TREE_DESCRIPTIONS[{act!r}]"


def test_type_editor_enter_on_inherited_field_opens_override(store):
    """Pressing Enter on an inherited field in TypeEditorScreen must open
    FieldDefScreen in override mode instead of crashing with TypeError."""
    base = ops.create_type(store, "Base")
    ops.add_field_def(store, "type", base, "priority", "integer")
    sub = ops.create_type(store, "Sub", parent_id=base)

    async def s(ui):
        await ui.press("g", "t")
        assert ui.screen_name == "TypeTreeScreen"
        # Move to Sub and open TypeEditorScreen
        await ui.press("G", "e")
        assert ui.screen_name == "TypeEditorScreen"
        assert ui.screen.type_id == sub
        # Move to the inherited 'priority' field row and press Enter
        await ui.press("G", "enter")
        assert ui.screen_name == "FieldDefScreen"
        assert ui.screen.override_type == sub
        await ui.press("q", "q", "q")

    run_ui(store, s)


def test_type_show_nodes_with_quotes_in_type_name(store):
    t = ops.create_type(store, 'My "Quoted" Type')
    ops.create_node(store, "Item", type_id=t)

    async def s(ui):
        await ui.press("g", "t", "G", "s")
        assert ui.screen_name == "SearchResultsScreen"
        assert len(ui.screen.items) == 1
        await ui.press("q", "q")

    run_ui(store, s)


def test_readonly_fold_all_and_expand_collapse_commands(tmp_path):
    """z R, z M, :expand, :collapse must work in memory on --readonly DBs."""
    p = tmp_path / "ro_fold.db"
    s0 = Store.open(p)
    a = ops.create_node(s0, "A")
    a1 = ops.create_node(s0, "A1", a)
    ops.create_node(s0, "A1a", a1)
    s0.close()

    ro = Store.open(p, readonly=True)

    async def s(ui):
        assert ui.visible() == ["A"]
        await ui.press("z", "R")
        assert ui.visible() == ["A", "  A1", "    A1a"]
        await ui.press("z", "M")
        assert ui.visible() == ["A"]
        await ui.cmd("expand")
        assert ui.visible() == ["A", "  A1", "    A1a"]
        await ui.cmd("collapse")
        assert ui.visible() == ["A"]

    run_ui(ro, s)
    ro.close()


def test_visual_mode_on_empty_tree_and_cleared_after_structural_ops(store):
    async def s_empty(ui):
        await ui.press("V")
        assert ui.screen.visual_anchor is None
        assert "-- VISUAL --" not in ui.screen.status.info

    run_ui(store, s_empty)

    ops.create_node(store, "A")
    ops.create_node(store, "B")
    ops.create_node(store, "C")

    async def s_ops(ui):
        # Visual select A+B, move down with J -> visual mode ends so next j doesn't re-select
        await ui.press("V", "j", "J")
        assert ui.screen.visual_anchor is None
        # Visual select + indent clears visual anchor
        await ui.press("g", "g", "j", "V", "greater_than_sign")
        assert ui.screen.visual_anchor is None
        # Visual select + undo clears visual anchor
        await ui.press("V", "u")
        assert ui.screen.visual_anchor is None
        # Visual select + M (pair move) clears visual anchor
        await ui.press("escape", "g", "g", "V", "j", "M", "enter")
        assert ui.screen.visual_anchor is None

    run_ui(store, s_ops)


def test_filtered_tree_left_arrow_navigates_to_parent(store):
    """In a filtered tree, ← must go to parent instead of getting stuck trying
    to collapse a node whose expansion is forced by the active filter."""
    a = ops.create_node(store, "A")
    a1 = ops.create_node(store, "A1", a)
    ops.create_node(store, "A1a #hit", a1)

    async def s(ui):
        await ui.cmd("filter #hit")
        assert ui.visible() == ["A", "  A1", "    A1a #hit"]
        await ui.goto("A1a #hit")
        await ui.press("left")
        assert ui.cursor_name == "A1"
        await ui.press("left")
        assert ui.cursor_name == "A"
        # Sorted filter: flat list, l must not crash or move unexpectedly
        await ui.cmd("filter #hit sort:name")
        assert ui.visible() == ["A1a #hit"]
        await ui.press("l", "left")
        assert ui.cursor_name == "A1a #hit"

    run_ui(store, s)


def test_clone_command_with_parent_and_child_selected(store):
    """Selecting a parent and its child then running :clone must clone the
    topmost node as a sibling, NOT inside itself."""
    a = ops.create_node(store, "A")
    ops.create_node(store, "A1", a)
    ops.set_expanded(store, a, True)

    async def s(ui):
        await ui.press("space", "space")  # select A and A1
        await ui.cmd("clone")
        assert ui.children(None) == ["A", "A"]
        roots = ui.store.index.children(None)
        assert [ui.store.index.get(c).name for c in ui.store.index.children(roots[0])] == ["A1"]
        assert [ui.store.index.get(c).name for c in ui.store.index.children(roots[1])] == ["A1"]

    run_ui(store, s)


def test_row_fields_formatting_multiline_and_link(store):
    a = ops.create_node(store, "Alpha")
    b = ops.create_node(store, "Beta")
    d_txt = ops.add_field_def(store, "node", a, "summary", "text")
    ops.set_field_value(store, a, d_txt, "line1\nline2")
    d_lnk = ops.add_field_def(store, "node", a, "ref", "node_link")
    ops.set_field_value(store, a, d_lnk, b)

    cfg = copy.deepcopy(DEFAULTS)
    cfg["tree"]["row_fields"] = ["summary", "ref"]

    async def s(ui):
        row_text = ui.screen.tree.get_row(0).plain
        assert "\n" not in row_text
        assert "summary=line1 …" in row_text
        assert "ref=Beta" in row_text

    run_ui(store, s, config=cfg)


def test_tag_rename_with_whitespace_normalizes_and_prompts_merge(store):
    a = ops.create_node(store, "A")
    ops.add_manual_tags(store, [a], ["old", "existing"])

    async def s(ui):
        await ui.cmd("tags")
        assert ui.screen_name == "TagBrowserScreen"
        # Move to #old (second tag alphabetically after #existing)
        await ui.press("j", "r", "ctrl+u")
        await ui.enter_text("  #EXISTING  ")
        assert "merge #old into it" in ui.status
        await ui.press("y")
        assert "merged #old → #existing" in ui.status
        await ui.press("q")

    run_ui(store, s)


def test_spreadsheet_point_mode_g_prefix_resets_after_motion(store):
    n = ops.create_node(store, "S")
    did = ops.add_field_def(store, "node", n, "Sheet", "spreadsheet")
    ops.set_field_value(store, n, did, '{"cells":{"A1":"1","A2":"2","A3":"3","A4":"4"}}')

    async def s(ui):
        await ui.press("S")
        # Move to B4 (row 3, col 1), start formula '=SUM(', press up to enter point mode on B3
        await ui.press("j", "j", "j", "l", "equals_sign")
        await ui.type("SUM(")
        await ui.press("up")
        assert ui.screen.pointing
        assert ui.screen._point_row == 2
        # Press 'g', then 'k' (not 'g'), then 'g' -> must NOT jump to row 0!
        await ui.press("g", "k", "g")
        assert ui.screen._point_row == 1
        # Pressing a second consecutive 'g' DOES jump to row 0
        await ui.press("g")
        assert ui.screen._point_row == 0
        await ui.press("escape", "escape", "q")

    run_ui(store, s)


def test_external_delete_while_in_details_or_move_pair_raises_clean_error(store):
    a = ops.create_node(store, "A")
    b = ops.create_node(store, "B")

    async def s_details(ui):
        await ui.press("e")
        assert ui.screen_name == "DetailsScreen"
        ops.trash_nodes(ui.store, [a])
        ops.purge_nodes(ui.store, [a])
        # Pressing E when node was purged externally must show clean error, not crash
        await ui.press("E")
        assert "node not found" in ui.status
        await ui.press("q")

    run_ui(store, s_details)
    assert store.index.is_live(b)


def test_concurrent_external_changes_across_screens(tmp_path):
    """Another session mutating/deleting the active node, type, field, or hoisted
    root must never crash any open TUI screen when check_external_changes runs."""
    db = tmp_path / "conc.db"
    s1 = Store.open(db)
    s2 = Store.open(db, session="web:other")
    t = ops.create_type(s1, "Custom")
    fd = ops.add_field_def(s1, "type", t, "info", "text")
    a = ops.create_node(s1, "RootA", type_id=t)
    a1 = ops.create_node(s1, "Child1", a)
    ops.set_field_value(s1, a, fd, "hello")
    sh_def = ops.add_field_def(s1, "node", a, "Sheet", "spreadsheet")
    b = ops.create_node(s1, "RootB")
    ops.set_expanded(s1, a, True)

    async def s(ui):
        # 1. DetailsScreen dismisses cleanly when node is trashed externally
        await ui.goto("RootA")
        await ui.press("e")
        assert ui.screen_name == "DetailsScreen"
        ops.trash_nodes(s2, [a])
        ui.app.check_external_changes()
        await ui.pilot.pause()
        assert ui.screen_name == "TreeScreen"
        assert ui.visible() == ["RootB"]

        # Restore A from s2 and verify TreeScreen picks it up
        ops.restore_nodes(s2, [a])
        ui.app.check_external_changes()
        await ui.pilot.pause()
        assert "RootA" in ui.visible()

        # 2. MarkdownScreen dismisses cleanly when node is trashed externally
        await ui.goto("RootA")
        await ui.press("v")
        assert ui.screen_name == "MarkdownScreen"
        ops.trash_nodes(s2, [a])
        ui.app.check_external_changes()
        await ui.pilot.pause()
        assert ui.screen_name == "TreeScreen"
        ops.restore_nodes(s2, [a])
        ui.app.check_external_changes()
        await ui.pilot.pause()

        # 3. SpreadsheetScreen dismisses cleanly when sheet field is deleted externally
        await ui.goto("RootA")
        await ui.press("S")
        assert ui.screen_name == "SpreadsheetScreen"
        ops.delete_field_def(s2, sh_def)
        ui.app.check_external_changes()
        await ui.pilot.pause()
        assert ui.screen_name == "TreeScreen"

        # 4. NodeBranchesScreen & NodeSnapshotsScreen dismiss cleanly when node trashed externally
        await ui.goto("RootA")
        await ui.press("g", "b")
        assert ui.screen_name == "NodeBranchesScreen"
        ops.trash_nodes(s2, [a])
        ui.app.check_external_changes()
        await ui.pilot.pause()
        assert ui.screen_name == "TreeScreen"
        ops.restore_nodes(s2, [a])
        ui.app.check_external_changes()
        await ui.pilot.pause()

        # 5. Hoisted TreeScreen unhoists cleanly when hoisted root is deleted externally
        await ui.goto("RootA")
        await ui.press("g", "h")
        assert ui.screen.tree.root == a
        ops.trash_nodes(s2, [a])
        ui.app.check_external_changes()
        await ui.pilot.pause()
        assert ui.screen.tree.root is None
        assert ui.visible() == ["RootB"]

        # 6. EventLogScreen refreshes live when external session writes
        await ui.press("g", "l")
        assert ui.screen_name == "EventLogScreen"
        before_count = len(ui.screen.items)
        ops.rename_node(s2, b, "RootB Renamed")
        ui.app.check_external_changes()
        await ui.pilot.pause()
        assert len(ui.screen.items) == before_count + 1
        assert ui.screen.items[0]["label"] == "Rename to 'RootB Renamed'"
        await ui.press("q")

    try:
        run_ui(s1, s)
    finally:
        s1.close()
        s2.close()


def test_paste_clears_visual_mode_and_narrow_status_bar_safe(store):
    ops.create_node(store, "One")
    ops.create_node(store, "Two")

    async def s(ui):
        await ui.press("Y")
        await ui.press("V", "j", "p")
        assert ui.screen.visual_anchor is None
        # Narrow status bar with message longer than available width never overflows or crashes
        ui.screen.status.set("a" * 200, info="b" * 200)

    run_ui(store, s)


def test_title_bar_shows_version_with_v_prefix(store):
    from treenode import __version__

    ops.create_node(store, "One")

    async def s(ui):
        rendered = str(ui.screen.query_one("#title").render())
        assert f"v{__version__}" in rendered
        assert "version" not in rendered.lower()

    run_ui(store, s)

