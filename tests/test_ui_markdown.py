"""Markdown viewer screen: viewing notes and text fields, Vim scrolling, TOC,
$EDITOR live-reload, undo/redo, and link handling."""

from treenode.core import ops
from treenode.ui.screens.markdown import EMPTY_FIELD_MD, EMPTY_NOTES_MD
from uihelp import run_ui


def test_view_notes_from_tree_and_empty_state(store):
    ops.create_node(store, "WithNotes", notes="# Heading\n\nSome **bold** text.")
    ops.create_node(store, "Blank")

    async def s(ui):
        # Node with notes
        await ui.press("v")
        assert ui.screen_name == "MarkdownScreen"
        assert "WithNotes" in str(ui.screen.query_one("#title").render())
        assert "# Heading" in ui.screen.viewer.source
        assert ui.screen.toc_visible is False
        await ui.press("q")
        assert ui.screen_name == "TreeScreen"

        # Node with empty notes shows hint
        await ui.press("j", "v")
        assert ui.screen_name == "MarkdownScreen"
        assert ui.screen.viewer.source == EMPTY_NOTES_MD
        await ui.press("escape")
        assert ui.screen_name == "TreeScreen"

    run_ui(store, s)


def test_edit_in_viewer_reloads_and_supports_undo_redo(store):
    n = ops.create_node(store, "Doc", notes="# Initial")
    seen: list[str] = []

    def editor(text: str) -> str:
        seen.append(text)
        return "# Updated\n\n- item one\n- item two #fromviewer"

    async def s(ui):
        await ui.press("v")
        assert ui.screen_name == "MarkdownScreen"
        await ui.press("E")
        assert seen == ["# Initial"]
        assert ui.store.get("node", n)["notes"] == "# Updated\n\n- item one\n- item two #fromviewer"
        assert "# Updated" in ui.screen.viewer.source
        assert "fromviewer" in ops.effective_tags(ui.store, n)

        # Undo and redo live-reload inside viewer
        await ui.press("u")
        assert ui.store.get("node", n)["notes"] == "# Initial"
        assert "# Initial" in ui.screen.viewer.source
        await ui.press("ctrl+r")
        assert "# Updated" in ui.screen.viewer.source

    run_ui(store, s, editor=editor)


def test_toc_toggle_and_vim_scrolling(store):
    body = "\n\n".join(f"## Section {i}\n\nParagraph {i} line." for i in range(40))
    ops.create_node(store, "Long", notes=body)

    async def s(ui):
        await ui.press("v")
        viewer = ui.screen.viewer
        assert ui.screen.toc_visible is False
        await ui.press("t")
        assert ui.screen.toc_visible is True
        assert ui.screen.toc.row_count() == 40
        await ui.press("t")
        assert ui.screen.toc_visible is False

        assert viewer.scroll_y == 0
        await ui.press("j", "j", "j")
        assert viewer.scroll_y > 0
        after_j = viewer.scroll_y
        await ui.press("ctrl+d")
        assert viewer.scroll_y > after_j
        await ui.press("G")
        at_bottom = viewer.scroll_y
        assert at_bottom > 0
        await ui.press("ctrl+u")
        assert viewer.scroll_y < at_bottom
        await ui.press("g", "g")
        assert viewer.scroll_y == 0

    run_ui(store, s)


def test_details_screen_views_text_field_or_notes(store):
    n = ops.create_node(store, "Item", notes="# Node Notes")
    d_text = ops.add_field_def(store, "node", n, "body", "text")
    d_empty = ops.add_field_def(store, "node", n, "draft", "text")
    d_str = ops.add_field_def(store, "node", n, "short", "string")
    ops.set_field_value(store, n, d_text, "## Field Heading\n\nBody text.")
    ops.set_field_value(store, n, d_str, "plain")

    def editor(text: str) -> str:
        return text + "\n\nAppended."

    async def s(ui):
        await ui.press("e")
        assert ui.screen_name == "DetailsScreen"

        # Cursor on Name row -> v views node notes
        await ui.press("v")
        assert ui.screen_name == "MarkdownScreen"
        assert ui.screen.field_def_id is None
        assert "# Node Notes" in ui.screen.viewer.source
        await ui.press("q")

        # Cursor on non-text field (string) -> v views node notes
        idx_str = next(i for i, r in enumerate(ui.screen.rows) if r.field and r.field.name == "short")
        ui.screen.lst.move_cursor(idx_str)
        await ui.settle()
        await ui.press("v")
        assert ui.screen.field_def_id is None
        assert "# Node Notes" in ui.screen.viewer.source
        await ui.press("q")

        # Cursor on text field -> v views and E edits that field
        idx_text = next(i for i, r in enumerate(ui.screen.rows) if r.field and r.field.name == "body")
        ui.screen.lst.move_cursor(idx_text)
        await ui.settle()
        await ui.press("v")
        assert ui.screen.field_def_id == d_text
        assert "body" in str(ui.screen.query_one("#title").render())
        assert "## Field Heading" in ui.screen.viewer.source
        await ui.press("E")
        assert ops.node_values(ui.store, n)[d_text].endswith("Appended.")
        assert "Appended." in ui.screen.viewer.source
        await ui.press("q")

        # Empty text field shows empty field hint
        idx_empty = next(i for i, r in enumerate(ui.screen.rows) if r.field and r.field.name == "draft")
        ui.screen.lst.move_cursor(idx_empty)
        await ui.settle()
        await ui.press("v")
        assert ui.screen.viewer.source == EMPTY_FIELD_MD

    run_ui(store, s, editor=editor)


def test_markdown_link_handling_and_help(store):
    ops.create_node(store, "Links", notes="# Top\n\n[Example](https://example.com) and [Jump](#top)")

    async def s(ui):
        await ui.press("v")
        # Every rendered link is clickable: its text carries an @click action
        viewer = ui.screen.viewer
        assert viewer.links == ["https://example.com", "#top"]
        clicks = {seg.style.meta["@click"] for line in viewer.lines for seg in line
                  if seg.style is not None and seg.style.meta.get("@click")}
        assert clicks == {"screen.click_link(0)", "screen.click_link(1)"}

        ui.screen.action_click_link(0)
        await ui.settle()
        assert ui.opened == ["https://example.com"]
        assert "opening https://example.com" in ui.status

        # Internal heading anchor works without calling url_opener or crashing
        ui.screen.action_click_link(1)
        await ui.settle()
        assert ui.opened == ["https://example.com"]

        # Unsupported relative link flashes error instead of crashing
        ui.screen.open_href("local.md")
        await ui.settle()
        assert "unsupported link" in ui.status

        # F1 help works on MarkdownScreen (and '?' alias)
        await ui.press("f1")
        assert ui.screen_name == "HelpScreen"
        help_txt = ui.screen.plain_text()
        assert "toggle table of contents" in help_txt
        assert "follow link" in help_txt
        assert "show backlinks" in help_txt
        await ui.press("q")
        await ui.press("question_mark")
        assert ui.screen_name == "HelpScreen"

    run_ui(store, s)


def test_wikilink_navigation_history_backlinks_and_goto_tree(store):
    proj = ops.create_node(store, "Projects")
    alpha = ops.create_node(
        store,
        "Alpha #p1",
        proj,
        notes="# Alpha\n\nGo to [[../Beta#Details|Beta details]] or [Web](https://example.com).",
    )
    beta_body = "# Beta\n\n" + "\n\n".join(f"Paragraph {i}." for i in range(30)) + "\n\n## Details\n\nTarget section!"
    beta = ops.create_node(store, "Beta", proj, notes=beta_body)

    async def s(ui):
        await ui.goto("Alpha #p1")
        await ui.press("v")
        assert ui.screen_name == "MarkdownScreen"
        assert ui.screen.node_id == alpha

        # Follow wiki link via keyboard link picker (`f`)
        await ui.press("f")
        assert ui.screen_name == "PickerScreen"
        await ui.type("Beta")
        await ui.press("enter")
        assert ui.screen_name == "MarkdownScreen"
        assert ui.screen.node_id == beta
        assert "Beta" in str(ui.screen.query_one("#title").render())
        assert ui.screen.viewer.scroll_y > 0  # scrolled to ## Details

        # Back (`Ctrl+o`) and forward (`Tab`) navigation history
        await ui.press("ctrl+o")
        assert ui.screen.node_id == alpha
        await ui.press("ctrl+o")
        assert "start of history" in ui.status
        await ui.press("tab")
        assert ui.screen.node_id == beta
        await ui.press("tab")
        assert "end of history" in ui.status

        # Backlinks picker (`b`) from Beta navigates back to Alpha
        await ui.press("b")
        assert ui.screen_name == "PickerScreen"
        await ui.press("enter")
        assert ui.screen_name == "MarkdownScreen"
        assert ui.screen.node_id == alpha

        # Follow URL via keyboard link picker
        await ui.press("f")
        await ui.type("Web")
        await ui.press("enter")
        assert ui.opened == ["https://example.com"]

        # Follow wiki link via mouse LinkClicked event
        ui.screen.open_href("treenode-wiki://0")
        await ui.settle()
        assert ui.screen.node_id == beta

        # `g d` jumps to currently viewed node in TreeScreen
        await ui.press("g", "d")
        assert ui.screen_name == "TreeScreen"
        assert ui.cursor_name == "Beta"

    run_ui(store, s)


def test_wikilink_ambiguous_and_broken_create(store):
    p1 = ops.create_node(store, "P1")
    ops.create_node(store, "Shared", p1, notes="# Shared in P1")
    p2 = ops.create_node(store, "P2")
    s2 = ops.create_node(store, "Shared", p2, notes="# Shared in P2")
    home = ops.create_node(
        store,
        "Home",
        notes="Pick [[Shared]], create [[NewChild]], dead [[NoParent/Leaf]].",
    )

    async def s(ui):
        await ui.goto("Home")
        await ui.press("v")

        # Ambiguous link opens candidate PickerScreen; choose second match (P2/Shared)
        await ui.press("f")
        await ui.type("Shared")
        await ui.press("enter")
        assert ui.screen_name == "PickerScreen"
        await ui.press("down", "enter")
        assert ui.screen_name == "MarkdownScreen"
        assert ui.screen.node_id == s2

        # Go back to Home
        await ui.press("ctrl+o")
        assert ui.screen.node_id == home

        # Broken uncreatable link flashes error
        await ui.press("f")
        await ui.type("NoParent")
        await ui.press("enter")
        assert "unresolved link" in ui.status
        assert ui.screen.node_id == home

        # Broken creatable link: decline ('n') does not create
        await ui.press("f")
        await ui.type("NewChild")
        await ui.press("enter")
        assert "Create node 'NewChild'" in ui.status
        await ui.press("n")
        assert ui.screen.node_id == home
        assert ui.store.index.children(home) == []

        # Confirm ('y') creates NewChild under Home and navigates to it
        await ui.press("f")
        await ui.type("NewChild")
        await ui.press("enter")
        await ui.press("y")
        kids = ui.store.index.children(home)
        assert len(kids) == 1
        assert ui.store.index.get(kids[0]).name == "NewChild"
        assert ui.screen.node_id == kids[0]

        # Going back to Home shows the link is now resolved (no [?] marker)
        await ui.press("ctrl+o")
        assert "NewChild [?]" not in ui.screen.viewer.source

    run_ui(store, s)


def test_wikilink_readonly_does_not_offer_create(store):
    ops.create_node(store, "Home", notes="Broken [[Missing]] link.")
    store.readonly = True

    async def s(ui):
        await ui.press("v")
        await ui.press("f")
        await ui.press("enter")
        assert "unresolved link" in ui.status
        assert "Create node" not in ui.status

    run_ui(store, s)


def test_render_markdown_headings_and_links():
    import io

    from rich.console import Console

    from treenode.ui.screens.markdown import render_markdown

    src = ("Intro with [ref link][r].\n\n# One\n\ntext\n\n```\n# not a heading\n```\n\n"
           "## Two\n\n- [web](https://a.example)\n\n[r]: https://r.example\n")
    console = Console(file=io.StringIO(), width=80)
    lines, heads, links = render_markdown(console, src, 60)
    plain = ["".join(s.text for s in line) for line in lines]
    assert [(h.level, h.text, h.slug) for h in heads] == [(1, "One", "one"), (2, "Two", "two")]
    for h in heads:
        assert h.text in plain[h.line]            # line numbers point at the heading
    assert not any(h.text == "not a heading" for h in heads)
    assert links == ["https://r.example", "https://a.example"]   # reference link survives the split


def test_heading_picker_and_toc_click(store):
    body = "\n\n".join(f"## Section {i}\n\n" + "\n\n".join(f"Para {i}.{j}" for j in range(5))
                       for i in range(20))
    ops.create_node(store, "Long", notes=body)

    async def s(ui):
        await ui.press("v")
        viewer = ui.screen.viewer
        target = viewer.headings[12]
        await ui.press("T")
        assert ui.screen_name == "PickerScreen"
        await ui.type("Section 12")
        await ui.press("enter")
        assert ui.screen_name == "MarkdownScreen"
        assert viewer.scroll_y == target.line

        await ui.press("g", "g")
        await ui.press("t")
        ui.screen._on_toc_click(5)
        await ui.settle()
        assert viewer.scroll_y == viewer.headings[5].line
        assert ui.screen.toc.cursor == 5          # TOC follows the scroll position

    run_ui(store, s)


def test_markdown_in_note_search_and_grep_jump(store):
    body = "\n\n".join(
        f"## Chapter {i}\n\nParagraph about {'OAuth refresh token' if i in (2, 10, 18) else 'something else'}."
        for i in range(22)
    )
    ops.create_node(store, "Auth Guide", notes=body)
    ops.create_node(store, "Unrelated", notes="nothing here")

    async def s(ui):
        # 1. Open Markdown reader and search with / + n / N + Esc clears search first
        await ui.goto("Auth Guide")
        await ui.press("v")
        assert ui.screen_name == "MarkdownScreen"
        viewer = ui.screen.viewer

        await ui.press("slash")
        await ui.enter_text("refresh token")
        assert viewer.search_query == "refresh token"
        assert len(viewer.search_matches) == 3
        assert viewer.match_index == 0
        assert "match 1/3" in ui.status

        await ui.press("n")
        assert viewer.match_index == 1
        assert "match 2/3" in ui.status
        line1 = viewer.search_matches[1][0]
        assert viewer.scroll_y <= line1 <= viewer.scroll_y + viewer.page_height

        await ui.press("n", "n")  # wraps around from 3 -> 1
        assert viewer.match_index == 0
        await ui.press("N")       # wraps backwards 1 -> 3
        assert viewer.match_index == 2

        # First Esc clears search highlight without leaving MarkdownScreen; second Esc closes it
        await ui.press("escape")
        assert ui.screen_name == "MarkdownScreen"
        assert viewer.search_query == "" and viewer.search_matches == []
        await ui.press("escape")
        assert ui.screen_name == "TreeScreen"

        # 2. g / full-text grep -> SearchResultsScreen with snippet -> v jumps into MarkdownScreen highlighted
        await ui.press("g", "slash")
        await ui.enter_text("refresh token")
        assert ui.screen_name == "SearchResultsScreen"
        # Node row + highlighted snippet row
        assert len(ui.screen.items) == 2
        await ui.press("v")
        assert ui.screen_name == "MarkdownScreen"
        assert ui.screen.viewer.search_query == "refresh"
        assert len(ui.screen.viewer.search_matches) == 3

    run_ui(store, s)
