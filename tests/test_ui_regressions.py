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
    VoiceReadoutsScreen,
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
    VoiceReadoutsScreen,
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


def test_vim_motions_counts_viewport_siblings_folds_and_yank(store):
    # Build a multi-level tree with 25+ visible rows for viewport & count tests
    a = ops.create_node(store, "Alpha")
    a1 = ops.create_node(store, "A1", a)
    ops.create_node(store, "A1-sub", a1)
    ops.create_node(store, "A2", a)
    b = ops.create_node(store, "Beta")
    ops.create_node(store, "B1", b)
    for i in range(60):
        ops.create_node(store, f"Row {i:02d}")

    async def s(ui):
        # z O / z C recursive subtree fold open & close
        await ui.goto("Alpha")
        await ui.press("z", "O")
        assert "    A1-sub" in ui.visible()
        # { / } sibling jumps skip over expanded children!
        await ui.press("}")
        assert ui.cursor_name == "Beta"
        await ui.press("2", "}")
        assert ui.cursor_name == "Row 01"
        await ui.press("{")
        assert ui.cursor_name == "Row 00"
        await ui.press("$")
        assert ui.cursor_name == "Row 59"
        await ui.press("0")  # 0 with no count buffer -> first sibling
        assert ui.cursor_name == "Alpha"
        await ui.press("}")
        assert ui.cursor_name == "Beta"
        await ui.press("^")
        assert ui.cursor_name == "Alpha"

        # 2h climbs two parent levels (A1-sub -> A1 -> Alpha)
        await ui.goto("A1-sub")
        await ui.press("2", "h")
        assert ui.cursor_name == "Alpha"
        await ui.press("z", "C")
        assert "  A1" not in ui.visible() and "    A1-sub" not in ui.visible()
        assert ui.cursor_name == "Alpha"

        # Numeric counts: 10j (zero inside count!), 3k, 5G, 2gg, escape cancels count
        tree = ui.screen.tree
        await ui.press("1", "0", "j")
        assert tree.cursor == 10
        await ui.press("3", "k")
        assert tree.cursor == 7
        await ui.press("5", "G")
        assert tree.cursor == 4
        await ui.press("2", "g", "g")
        assert tree.cursor == 1
        await ui.press("5", "escape", "j")
        assert tree.cursor == 2

        # Viewport positioning (zz, zt, zb, ctrl+e, ctrl+y, H, L)
        await ui.press("1", "5", "G")
        await ui.press("z", "t")
        top_after_zt = round(tree.scroll_offset.y)
        assert top_after_zt == tree.cursor
        await ui.press("z", "z")
        assert round(tree.scroll_offset.y) <= tree.cursor
        await ui.press("z", "b")
        assert tree.cursor >= round(tree.scroll_offset.y)
        await ui.press("H")
        assert tree.cursor == round(tree.scroll_offset.y)
        await ui.press("L")
        assert tree.cursor == min(tree.row_count() - 1,
                                  round(tree.scroll_offset.y) + tree.page_height - 1)
        await ui.press("g", "g")
        await ui.press("3", "ctrl+e")
        assert round(tree.scroll_offset.y) == 3
        await ui.press("2", "ctrl+y")
        assert round(tree.scroll_offset.y) == 1

        # r rename alias
        await ui.goto("Beta")
        await ui.press("r")
        await ui.press("ctrl+u")
        await ui.enter_text("Beta Renamed")
        assert ui.cursor_name == "Beta Renamed"

        # y y yank and visual single y yank
        await ui.goto("Beta Renamed")
        await ui.press("y", "y")
        assert ui.app.register is not None and ui.app.register[0] == "yank"
        await ui.press("V", "j", "y")
        assert ui.screen.visual_anchor is None
        assert len(ui.app.register[1]) == 2

        # :w flashes already saved; Details L still opens EventLogScreen
        await ui.cmd("w")
        assert "already saved" in ui.status
        await ui.press("e")
        assert ui.screen_name == "DetailsScreen"
        await ui.press("L")
        assert ui.screen_name == "EventLogScreen"
        await ui.press("q", "q")
        assert ui.screen_name == "TreeScreen"

    run_ui(store, s)


def test_vim_dot_repeat_count_edits_and_quit_aliases(store):
    task_t = ops.create_type(store, "Task")
    t_done = ops.add_field_def(store, "type", task_t, "completed", "checkbox")
    n1 = ops.create_node(store, "Day 2026-12-01", type_id=task_t)
    n2 = ops.create_node(store, "Two", type_id=task_t)
    n3 = ops.create_node(store, "Three", type_id=task_t)

    async def s(ui):
        # Dot repeat on checkbox toggle
        await ui.goto("Day 2026-12-01")
        await ui.press("c")
        assert ops.node_values(store, n1)[t_done] is True
        await ui.goto("Two")
        await ui.press(".")
        assert ops.node_values(store, n2)[t_done] is True

        # Counted fill series (3+) + counted undo (2u) + counted redo (2ctrl+r)
        await ui.goto("Day 2026-12-01")
        await ui.press("3", "plus")
        names = [store.index.get(i).name for i in store.index.roots()]
        assert names[:4] == ["Day 2026-12-01", "Day 2026-12-02", "Day 2026-12-03", "Day 2026-12-04"]

        # Dot repeat on fill_series (adds Day 2026-12-05)
        await ui.press(".")
        names = [store.index.get(i).name for i in store.index.roots()]
        assert "Day 2026-12-05" in names

        # 2u undoes last 2 actions (Day 12-05 and the 3+ batch)
        await ui.press("2", "u")
        assert [store.index.get(i).name for i in store.index.roots()] == ["Day 2026-12-01", "Two", "Three"]
        await ui.press("2", "ctrl+r")
        assert "Day 2026-12-05" in [store.index.get(i).name for i in store.index.roots()]

        # Counted shift (2J / 2K) and dot repeat on add_sibling_below
        await ui.goto("Day 2026-12-01")
        await ui.press("2", "J")
        assert [store.index.get(i).name for i in store.index.roots()][2] == "Day 2026-12-01"
        await ui.press("2", "K")
        assert [store.index.get(i).name for i in store.index.roots()][0] == "Day 2026-12-01"

        await ui.goto("Three")
        await ui.press("o")
        await ui.enter_text("RepeatMe")
        await ui.press("2", ".")
        roots = [store.index.get(i).name for i in store.index.roots()]
        assert roots.count("RepeatMe") == 3

        # :wq exits cleanly
        await ui.cmd("wq")

    run_ui(store, s)
    assert n3 in store.index


def test_vim_zq_exits_and_spreadsheet_digits_unaffected(store):
    n = ops.create_node(store, "SheetNode")
    ops.add_field_def(store, "node", n, "Sheet", "spreadsheet")

    async def s(ui):
        await ui.press("S")
        assert ui.screen_name == "SpreadsheetScreen"
        # Direct digit entry in spreadsheet must still edit cell, not start a count!
        await ui.type("42")
        await ui.press("enter")
        assert ui.screen.grid.sheet.cells.get("A1") == "42"
        await ui.press("q")
        assert ui.screen_name == "TreeScreen"
        await ui.press("Z", "Q")

    run_ui(store, s)


def test_full_text_query_snippets_and_grep_command(store):
    from treenode.core.query import (
        build_grep_query,
        extract_search_terms,
        match_snippet,
        parse_query,
        run_query,
    )

    assert build_grep_query('oauth "refresh token" #auth -draft') == 'text:oauth text:"refresh token" #auth -text:draft'
    assert build_grep_query("text:already OR notes:foo") == "text:already OR notes:foo"

    a = ops.create_node(store, "OAuth Config", notes="Setup guide.\nRotate the refresh token every 90 days.")
    b = ops.create_node(store, "Mobile App", notes="No mention in notes.")
    f_sum = ops.add_field_def(store, "node", b, "summary", "string")
    ops.set_field_value(store, b, f_sum, "Uses OAuth PKCE flow for sign-in")
    f_num = ops.add_field_def(store, "node", b, "code", "integer")
    ops.set_field_value(store, b, f_num, 12345)
    c = ops.create_node(store, "OAuth Name Only")

    # text: matches name, notes, and string/text fields (not integers)
    assert set(run_query(store, "text:oauth")) == {a, b, c}
    assert run_query(store, "text:refresh") == [a]
    assert run_query(store, "text:pkce") == [b]
    assert run_query(store, "text:12345") == []

    # Snippets: notes preferred, falls back to string/text field with source label, None for name-only match
    terms = extract_search_terms(parse_query("text:oauth"))
    sn_a = match_snippet(store, a, terms)
    assert sn_a is None  # 'oauth' only in a's name, not notes
    sn_b = match_snippet(store, b, terms)
    assert sn_b is not None and sn_b.source == "summary"
    assert sn_b.text[sn_b.spans[0][0]:sn_b.spans[0][1]].lower() == "oauth"

    terms_r = extract_search_terms(parse_query("text:refresh"))
    sn_r = match_snippet(store, a, terms_r)
    assert sn_r is not None and sn_r.source == "notes"
    assert "refresh" in sn_r.text.lower()
    assert sn_r.text[sn_r.spans[0][0]:sn_r.spans[0][1]].lower() == "refresh"

    # Long line excerpt windowing with ellipsis
    long_node = ops.create_node(store, "Long", notes=("x" * 100) + " TARGET_WORD " + ("y" * 100))
    sn_l = match_snippet(store, long_node, extract_search_terms(parse_query("notes:target_word")), max_len=40)
    assert sn_l is not None and sn_l.text.startswith("…") and sn_l.text.endswith("…")
    assert any(sn_l.text[s:e] == "TARGET_WORD" for s, e in sn_l.spans)

    # TUI :grep opens SearchResultsScreen with highlighted snippet
    async def s(ui):
        await ui.cmd("grep pkce")
        assert ui.screen_name == "SearchResultsScreen"
        assert ui.screen.ids == [b]
        assert len(ui.screen.items) == 2  # node row + field snippet row
        await ui.press("q")

    run_ui(store, s)

