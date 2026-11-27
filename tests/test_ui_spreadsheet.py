"""TUI tests for SpreadsheetScreen, tree/details shortcuts, cell editing,
formulas, range copy/paste, row/col ops, CSV I/O, undo/redo, and sync."""

from textual import events

from treenode import clipboard
from treenode.core import ops
from treenode.core.fields import Kind
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from uihelp import run_ui


def test_open_from_tree_creates_picks_and_respects_cancel(store):
    n_none = ops.create_node(store, "EmptyNode")
    n_one = ops.create_node(store, "OneSheet")
    d_one = ops.add_field_def(store, "node", n_one, "Budget", Kind.SPREADSHEET)
    n_two = ops.create_node(store, "TwoSheets")
    d_a = ops.add_field_def(store, "node", n_two, "Income", Kind.SPREADSHEET)
    d_b = ops.add_field_def(store, "node", n_two, "Expenses", Kind.SPREADSHEET)
    # Conflict name: a string field already named 'Sheet'
    n_conflict = ops.create_node(store, "ConflictNode")
    ops.add_field_def(store, "node", n_conflict, "Sheet", Kind.STRING)

    async def s(ui):
        # 0 sheets + cancel 'n' -> stays on TreeScreen
        await ui.press("S")
        await ui.press("n")
        assert ui.screen_name == "TreeScreen"
        assert ops.spreadsheet_fields(ui.store, n_none) == []

        # 0 sheets + confirm 'y' -> creates 'Sheet' and opens SpreadsheetScreen
        await ui.press("S")
        await ui.press("y")
        assert ui.screen_name == "SpreadsheetScreen"
        assert len(ops.spreadsheet_fields(ui.store, n_none)) == 1
        assert ops.spreadsheet_fields(ui.store, n_none)[0].name == "Sheet"
        await ui.press("q")
        assert ui.screen_name == "TreeScreen"

        # 1 sheet -> opens directly
        await ui.goto("OneSheet")
        await ui.press("S")
        assert ui.screen_name == "SpreadsheetScreen"
        assert ui.screen.field_def_id == d_one
        await ui.press("q")

        # 2 sheets -> opens picker, pick second ('Expenses')
        await ui.goto("TwoSheets")
        await ui.press("S")
        assert ui.screen_name == "PickerScreen"
        await ui.press("down", "enter")
        assert ui.screen_name == "SpreadsheetScreen"
        assert ui.screen.field_def_id == d_b
        await ui.press("q")

        # Name conflict -> creates 'Sheet 2'
        await ui.goto("ConflictNode")
        await ui.press("S")
        await ui.press("y")
        assert ui.screen_name == "SpreadsheetScreen"
        sfields = ops.spreadsheet_fields(ui.store, n_conflict)
        assert [f.name for f in sfields] == ["Sheet 2"]
        await ui.press("q")

        # :sheet command opens existing sheet
        await ui.goto("OneSheet")
        await ui.cmd("sheet")
        assert ui.screen_name == "SpreadsheetScreen"
        assert ui.screen.field_def_id == d_one

    run_ui(store, s)


def test_edit_values_formulas_navigation_and_undo(store):
    n = ops.create_node(store, "Calc")
    did = ops.add_field_def(store, "node", n, "Sheet", Kind.SPREADSHEET)

    async def s(ui):
        await ui.press("S")
        assert ui.screen_name == "SpreadsheetScreen"
        scr = ui.screen

        # Direct numeric entry in A1 -> Enter commits and moves down to A2
        await ui.type("1")
        assert scr.editing is True
        await ui.type("0")
        await ui.press("enter")
        assert scr.editing is False
        assert (scr.grid.cur_row, scr.grid.cur_col) == (1, 0)

        # Direct numeric entry in A2 -> Tab commits and moves right to B2
        await ui.type("25")
        await ui.press("tab")
        assert (scr.grid.cur_row, scr.grid.cur_col) == (1, 1)

        # Move to A3 and type formula '=SUM(A1:A2)'
        await ui.press("h", "j")
        assert (scr.grid.cur_row, scr.grid.cur_col) == (2, 0)
        await ui.press("equals_sign")
        assert scr.editing is True
        await ui.type("SUM(A1:A2)")
        await ui.press("enter")

        sheet = ops.node_values(ui.store, n)[did]
        ev = sheet.evaluate()
        assert ev["A1"].display == "10"
        assert ev["A2"].display == "25"
        assert ev["A3"].display == "35"

        # Edit existing cell with 'i' then Escape cancels without saving
        await ui.press("k")  # back to A3
        await ui.press("i")
        assert scr.editing is True
        await ui.type("+999")
        await ui.press("escape")
        assert scr.editing is False
        assert ops.node_values(ui.store, n)[did].get_raw(2, 0) == "=SUM(A1:A2)"

        # Replace with 'c' in B1
        await ui.press("g", "g", "l")  # A1 -> B1
        assert (scr.grid.cur_row, scr.grid.cur_col) == (0, 1)
        await ui.press("c")
        await ui.type("Label")
        await ui.press("enter")
        assert ops.node_values(ui.store, n)[did].get_raw(0, 1) == "Label"

        # Undo and redo live-reload grid
        await ui.press("u")
        assert ops.node_values(ui.store, n)[did].get_raw(0, 1) == ""
        assert "B1" not in scr.grid.evaluated
        await ui.press("ctrl+r")
        assert ops.node_values(ui.store, n)[did].get_raw(0, 1) == "Label"
        assert scr.grid.evaluated["B1"].display == "Label"

        # Help screen works
        await ui.press("question_mark")
        assert ui.screen_name == "HelpScreen"
        await ui.press("q")
        assert ui.screen_name == "SpreadsheetScreen"

    run_ui(store, s)


def test_visual_range_yank_paste_and_clear(store):
    n = ops.create_node(store, "Budget")
    did = ops.add_field_def(store, "node", n, "Q1", Kind.SPREADSHEET)
    seed = (Sheet.empty()
            .set_cell(0, 0, "10").set_cell(0, 1, "2").set_cell(0, 2, "=A1*B1")
            .set_cell(1, 0, "15").set_cell(1, 1, "4"))
    ops.update_sheet(store, n, did, seed)

    async def s(ui):
        await ui.press("S")
        scr = ui.screen

        # Visual selection over A1:B2 shows range stats in info_text
        await ui.press("v", "j", "l")
        assert scr.grid.anchor == (0, 0)
        info = scr.info_text()
        assert "A1:B2" in info
        assert "sum=31" in info

        # Escape clears visual selection without closing screen
        await ui.press("escape")
        assert ui.screen_name == "SpreadsheetScreen"
        assert scr.grid.anchor is None

        # Yank C1 (=A1*B1) and paste at C2 -> shifts to =A2*B2 (=60)
        await ui.press("g", "g", "l", "l")  # C1
        await ui.press("y")
        assert ui.copied[-1] == "20"
        await ui.press("j", "p")
        sheet = ops.node_values(ui.store, n)[did]
        assert sheet.get_raw(1, 2) == "=A2*B2"
        assert sheet.evaluate()["C2"].display == "60"

        # Visual clear A2:C2
        await ui.press("circumflex_accent", "v", "l", "l", "x")
        sheet = ops.node_values(ui.store, n)[did]
        assert sheet.get_raw(1, 0) == ""
        assert sheet.get_raw(1, 1) == ""
        assert sheet.get_raw(1, 2) == ""

        # Visual clear A1:B1 with a single 'd' (vim visual delete)
        await ui.press("g", "g", "v", "l", "d")
        assert scr.grid.anchor is None
        sheet = ops.node_values(ui.store, n)[did]
        assert sheet.get_raw(0, 0) == ""
        assert sheet.get_raw(0, 1) == ""
        assert sheet.get_raw(0, 2) == "=A1*B1"

        # Normal mode still treats 'd' as a prefix ('d d' clears cell)
        await ui.press("l", "d")
        assert ui.status == "d …"
        assert ops.node_values(ui.store, n)[did].get_raw(0, 2) == "=A1*B1"
        await ui.press("d")
        assert ops.node_values(ui.store, n)[did].get_raw(0, 2) == ""

    run_ui(store, s)


def test_row_col_ops_widths_and_csv_io(store, tmp_path):
    n = ops.create_node(store, "Ops")
    did = ops.add_field_def(store, "node", n, "Data", Kind.SPREADSHEET)
    seed = (Sheet.empty()
            .set_cell(0, 0, "10")
            .set_cell(1, 0, "20")
            .set_cell(2, 0, "=SUM(A1:A2)"))
    ops.update_sheet(store, n, did, seed)

    csv_out = tmp_path / "out.csv"
    csv_in = tmp_path / "in.csv"
    csv_in.write_text("Name,Qty\nApples,5\nPears,7\nTotal,=SUM(B2:B3)\n", encoding="utf-8")

    async def s(ui):
        await ui.press("S")
        scr = ui.screen

        # Insert row below A1 -> formula shifts to =SUM(A1:A3)
        await ui.press("o")
        assert scr.grid.cur_row == 1
        assert ops.node_values(ui.store, n)[did].get_raw(3, 0) == "=SUM(A1:A3)"

        # Delete that blank row -> formula returns to =SUM(A1:A2)
        await ui.press("d", "r")
        assert ops.node_values(ui.store, n)[did].get_raw(2, 0) == "=SUM(A1:A2)"

        # Insert column left of A -> shifts A->B, formula becomes =SUM(B1:B2)
        await ui.press("g", "g", "A")
        assert ops.node_values(ui.store, n)[did].get_raw(2, 1) == "=SUM(B1:B2)"

        # Delete column A -> shifts back
        await ui.press("d", "c")
        assert ops.node_values(ui.store, n)[did].get_raw(2, 0) == "=SUM(A1:A2)"

        # Widen, narrow, auto-fit column A
        w0 = scr.grid.sheet.col_width(0)
        await ui.press("greater_than_sign")
        assert scr.grid.sheet.col_width(0) == w0 + 2
        await ui.press("less_than_sign")
        assert scr.grid.sheet.col_width(0) == w0
        await ui.press("g", "a")
        assert scr.grid.sheet.col_width(0) >= 6

        # Export CSV
        await ui.press("W")
        await ui.enter_text(str(csv_out))
        assert csv_out.read_text(encoding="utf-8") == "10\n20\n30\n"

        # Import CSV
        await ui.press("I")
        await ui.enter_text(str(csv_in))
        ev = ops.node_values(ui.store, n)[did].evaluate()
        assert ev["A2"].display == "Apples"
        assert ev["B4"].display == "12"

    run_ui(store, s)


def test_details_screen_opens_spreadsheet_and_live_sync(tmp_path):
    db = tmp_path / "sync.db"
    s1 = Store.open(db)
    n = ops.create_node(s1, "SyncNode")
    did = ops.add_field_def(s1, "node", n, "Metrics", Kind.SPREADSHEET)
    s2 = Store.open(db, session="other")

    async def scenario(ui):
        # Open via DetailsScreen
        await ui.press("e")
        assert ui.screen_name == "DetailsScreen"
        await ui.press("S")
        assert ui.screen_name == "SpreadsheetScreen"

        # External session edits A1 -> on_external_change reloads grid
        ops.update_sheet(s2, n, did, Sheet.empty().set_cell(0, 0, "777"))
        assert ui.app.check_external_changes() is True
        await ui.settle()
        assert ui.screen.grid.evaluated["A1"].display == "777"

        # While editing in formula bar, external change must NOT clobber input
        await ui.press("l")  # move to B1
        await ui.press("i")
        await ui.type("typing")
        ops.update_sheet(s2, n, did, Sheet.empty().set_cell(0, 0, "888"))
        ui.app.check_external_changes()
        await ui.settle()
        assert ui.screen.editing is True
        assert ui.screen.formula_input.value == "typing"
        await ui.press("escape")

        # Return to DetailsScreen -> shows updated summary
        await ui.press("q")
        assert ui.screen_name == "DetailsScreen"
        row_texts = [r.text.plain for r in ui.screen.rows]
        assert any("1×1 · 1 cell" in t for t in row_texts)

    try:
        run_ui(s1, scenario)
    finally:
        s2.close()
        s1.close()


def test_wide_tall_scrolling_and_readonly_tui(tmp_path):
    db = tmp_path / "ro_tui.db"
    s = Store.open(db)
    n = ops.create_node(s, "BigSheet")
    did = ops.add_field_def(s, "node", n, "Grid", Kind.SPREADSHEET)
    sh = (Sheet.empty()
          .set_cell(0, 0, "Origin")
          .set_cell(45, 28, "99")
          .set_cell(45, 29, "=AC46*2"))
    ops.update_sheet(s, n, did, sh)
    s.close()

    ro = Store.open(db, readonly=True)

    async def scenario(ui):
        await ui.press("S")
        assert ui.screen_name == "SpreadsheetScreen"
        scr = ui.screen

        # Jump to bottom ('G') and last used col ('$') -> grid scrolls cleanly
        await ui.press("G")
        assert scr.grid.cur_row == 45
        assert scr.grid.scroll_row > 0
        await ui.press("dollar_sign")
        assert scr.grid.cur_col == 29
        assert scr.grid.scroll_col > 0
        assert scr.grid.evaluated["AD46"].display == "198"

        # Jump back to col A ('^') and A1 ('g g')
        await ui.press("circumflex_accent")
        assert scr.grid.cur_col == 0
        assert scr.grid.scroll_col == 0
        await ui.press("g", "g")
        assert (scr.grid.cur_row, scr.grid.cur_col) == (0, 0)

        # Read-only mode refuses edit and flashes error without crashing
        await ui.press("i")
        assert scr.editing is False
        assert "read-only" in ui.status.lower()
        await ui.press("x")
        assert "read-only" in ui.status.lower()

    try:
        run_ui(ro, scenario)
    finally:
        ro.close()


def test_tui_formula_point_mode_range_f4_operators_and_escape(store):
    n = ops.create_node(store, "PointCalc")
    did = ops.add_field_def(store, "node", n, "Sheet", Kind.SPREADSHEET)
    seed = (Sheet.empty()
            .set_cell(0, 0, "10")
            .set_cell(1, 0, "20")
            .set_cell(2, 0, "30")
            .set_cell(0, 1, "5"))
    ops.update_sheet(store, n, did, seed)

    async def s(ui):
        await ui.press("S")
        scr = ui.screen

        # 1. Move to A4 (row 3, col 0), type '=SUM(', press Up (auto-enters Point at A3),
        #    Shift+Up twice -> A1:A3, F4 -> $A$1:$A$3, Enter auto-closes ')' and commits!
        await ui.press("j", "j", "j")
        assert (scr.grid.cur_row, scr.grid.cur_col) == (3, 0)
        await ui.press("equals_sign")
        await ui.type("SUM(")
        await ui.press("up")
        assert scr.pointing is True
        assert scr.formula_input.value == "=SUM(A3"
        assert scr.grid.point_cursor == (2, 0)

        await ui.press("shift+up", "shift+up")
        assert scr.formula_input.value == "=SUM(A1:A3"
        assert scr.grid.point_range == (0, 0, 2, 0)

        await ui.press("f4")
        assert scr.formula_input.value == "=SUM($A$1:$A$3"
        await ui.press("enter")
        assert scr.editing is False and scr.pointing is False
        sh = ops.node_values(ui.store, n)[did]
        assert sh.get_raw(3, 0) == "=SUM($A$1:$A$3)"
        assert sh.evaluate()["A4"].display == "60"

        # 2. Fluid multi-ref formula via Ctrl+p + vim hjkl + '+' operator + Escape restore
        await ui.press("g", "g", "l", "j")  # B2 (row 1, col 1)
        assert (scr.grid.cur_row, scr.grid.cur_col) == (1, 1)
        await ui.press("equals_sign")
        await ui.press("ctrl+p", "h")  # point at A2
        assert scr.pointing is True
        assert scr.formula_input.value == "=A2"

        # Typing '+' accepts A2, appends '+', returns to formula typing
        await ui.press("plus")
        assert scr.pointing is False and scr.editing is True
        assert scr.formula_input.value == "=A2+"

        # Press Up (points at B1), then Escape cancels just that pick -> back to '=A2+'
        await ui.press("up")
        assert scr.pointing is True and scr.formula_input.value == "=A2+B1"
        await ui.press("escape")
        assert scr.pointing is False and scr.editing is True
        assert scr.formula_input.value == "=A2+"

        # Now pick B1 via Ctrl+p + k, press Enter -> commits '=A2+B1' (=25)
        await ui.press("ctrl+p", "k", "enter")
        assert scr.editing is False
        sh = ops.node_values(ui.store, n)[did]
        assert sh.get_raw(1, 1) == "=A2+B1"
        assert sh.evaluate()["B2"].display == "25"

        # 3. Vim 'v' range anchoring inside Point mode (B3 = '=SUM(A1:A2)')
        assert (scr.grid.cur_row, scr.grid.cur_col) == (2, 1)  # Enter moved down to B3
        await ui.press("equals_sign")
        await ui.type("SUM(")
        await ui.press("ctrl+p", "h", "k", "v", "k")  # B3 -> A3 -> A2 (anchor) -> A1:A2
        assert scr.formula_input.value == "=SUM(A1:A2"
        await ui.press("enter")
        sh = ops.node_values(ui.store, n)[did]
        assert sh.get_raw(2, 1) == "=SUM(A1:A2)"
        assert sh.evaluate()["B3"].display == "30"

    run_ui(store, s)


def test_tui_bracketed_paste_and_gp_clipboard(store, monkeypatch):
    n = ops.create_node(store, "PasteTest")
    did = ops.add_field_def(store, "node", n, "Sheet", Kind.SPREADSHEET)
    monkeypatch.setattr(clipboard, "paste", lambda: "A\tB\n10\t20\nTotal\t=SUM(A2:B2)\n")

    async def s(ui):
        await ui.press("S")
        scr = ui.screen

        # 1. Local clipboard paste via 'g p' at A1
        await ui.press("g", "p")
        sh = ops.node_values(ui.store, n)[did]
        ev = sh.evaluate()
        assert ev["A1"].display == "A"
        assert ev["B2"].display == "20"
        assert ev["B3"].display == "30"

        # 2. Terminal bracketed paste (over SSH) in Normal mode at D1
        await ui.press("g", "g", "l", "l", "l")  # D1
        assert (scr.grid.cur_row, scr.grid.cur_col) == (0, 3)
        scr.grid.post_message(events.Paste("X\tY\n3\t4\nSum\t=D2+E2\n"))
        await ui.settle()
        sh = ops.node_values(ui.store, n)[did]
        ev = sh.evaluate()
        assert ev["D1"].display == "X"
        assert ev["E2"].display == "4"
        assert ev["E3"].display == "7"

        # Undo reverts the bracketed paste as a single action
        await ui.press("u")
        sh = ops.node_values(ui.store, n)[did]
        assert sh.get_raw(0, 3) == ""
        assert sh.get_raw(2, 4) == ""

        # 3. Bracketed paste while editing a single cell pastes into formula bar, NOT grid!
        await ui.press("g", "g", "i")  # edit A1 ('A')
        assert scr.editing is True
        scr.formula_input.post_message(events.Paste("123"))
        await ui.settle()
        await ui.press("enter")
        sh = ops.node_values(ui.store, n)[did]
        assert sh.get_raw(0, 0) == "A123"

    run_ui(store, s)


def test_tui_paste_fill_range_and_point_mode_jumps(store):
    n = ops.create_node(store, "FillJump")
    did = ops.add_field_def(store, "node", n, "Sheet", Kind.SPREADSHEET)
    seed = Sheet.empty()
    for r in range(20):
        seed = seed.set_cell(r, 0, str(r + 1)).set_cell(r, 1, "2")
    seed = seed.set_cell(0, 2, "=A1*B1")
    ops.update_sheet(store, n, did, seed)

    async def s(ui):
        await ui.press("S")
        scr = ui.screen

        # 1. Yank C1 (=A1*B1), visually select C2:C5, press 'p' -> fills C2:C5 with shifted formulas!
        await ui.press("l", "l")  # C1
        await ui.press("y")
        await ui.press("j", "v", "j", "j", "j", "p")  # C2:C5
        sh = ops.node_values(ui.store, n)[did]
        ev = sh.evaluate()
        assert sh.get_raw(1, 2) == "=A2*B2" and ev["C2"].display == "4"
        assert sh.get_raw(4, 2) == "=A5*B5" and ev["C5"].display == "10"

        # 2. Point-mode jumps: go to A21 (row 20, col 0), type '=SUM(', press Up (A20),
        #    press 'v' then 'g g' -> selects A1:A20 in one shot! Commit -> 210!
        await ui.press("G", "circumflex_accent", "j")  # row 20, col 0 (A21)
        assert (scr.grid.cur_row, scr.grid.cur_col) == (20, 0)
        await ui.press("equals_sign")
        await ui.type("SUM(")
        await ui.press("up")
        assert scr.formula_input.value == "=SUM(A20"
        await ui.press("v", "g", "g")
        assert scr.formula_input.value == "=SUM(A1:A20"
        await ui.press("enter")
        sh = ops.node_values(ui.store, n)[did]
        assert sh.get_raw(20, 0) == "=SUM(A1:A20)"
        assert sh.evaluate()["A21"].display == "210"

        # 3. Point-mode Ctrl+Shift+Up jump in B21 (=SUM(B1:B20) = 40)
        await ui.press("k", "l")  # B21 (row 20, col 1)
        assert (scr.grid.cur_row, scr.grid.cur_col) == (20, 1)
        await ui.press("equals_sign")
        await ui.type("SUM(")
        await ui.press("up", "ctrl+shift+up")
        assert scr.formula_input.value == "=SUM(B1:B20"
        await ui.press("enter")
        sh = ops.node_values(ui.store, n)[did]
        assert sh.evaluate()["B21"].display == "40"

    run_ui(store, s)


def test_tui_wide_unicode_alignment_and_clipboard_range_tile(store):
    from rich.cells import cell_len

    n = ops.create_node(store, "Unicode")
    did = ops.add_field_def(store, "node", n, "Sheet", Kind.SPREADSHEET)
    ops.update_sheet(
        store, n, did,
        Sheet.empty().set_cell(0, 0, "日本語テスト").set_cell(0, 1, "⊞"),
    )

    async def s(ui):
        await ui.press("S")
        scr = ui.screen
        for txt in ("日本語テスト", "⊞", "hello\tworld", "a\nb"):
            fitted = scr.grid._fit_cell(txt, 10, align_right=False)
            assert cell_len(fitted) == 10
        # Visually select B2:B4 and bracketed-paste "7" -> tiles across B2:B4!
        await ui.press("l", "j", "v", "j", "j")
        scr.grid.post_message(events.Paste("7"))
        await ui.settle()
        sh = ops.node_values(ui.store, n)[did]
        assert sh.get_raw(1, 1) == "7"
        assert sh.get_raw(2, 1) == "7"
        assert sh.get_raw(3, 1) == "7"

    run_ui(store, s)


def test_tui_details_move_spreadsheet_field_to_other_node(store):
    src = ops.create_node(store, "Origin")
    dst = ops.create_node(store, "Destination")
    did = ops.add_field_def(store, "node", src, "Plan", Kind.SPREADSHEET)
    sh = Sheet.empty().set_cell(0, 0, "42").set_cell(0, 1, "=A1+8")
    ops.update_sheet(store, src, did, sh)

    async def s(ui):
        await ui.press("e")
        assert ui.screen_name == "DetailsScreen"
        idx = next(i for i, r in enumerate(ui.screen.rows) if r.field and r.field.name == "Plan")
        ui.screen.lst.move_cursor(idx)
        await ui.settle()

        # Press 'M' -> pick Destination -> field moves with full data!
        await ui.press("M")
        assert ui.screen_name == "PickerScreen"
        await ui.enter_text("Destination")
        assert ui.screen_name == "DetailsScreen"
        assert ops.spreadsheet_fields(ui.store, src) == []
        dst_fields = ops.spreadsheet_fields(ui.store, dst)
        assert len(dst_fields) == 1
        assert ops.node_values(ui.store, dst)[dst_fields[0].id] == sh

        # Undo in DetailsScreen brings it back
        await ui.press("u")
        assert len(ops.spreadsheet_fields(ui.store, src)) == 1
        assert ops.spreadsheet_fields(ui.store, dst) == []

    run_ui(store, s)


def test_tui_arrow_commit_on_direct_entry_and_caret_in_edit_mode(store):
    n = ops.create_node(store, "Arrows")
    did = ops.add_field_def(store, "node", n, "Sheet", Kind.SPREADSHEET)

    async def s(ui):
        await ui.press("S")
        scr = ui.screen

        # Direct numeric entry: type '12' then Down -> commits A1='12' and moves to A2!
        await ui.type("12")
        await ui.press("down")
        assert scr.editing is False
        assert (scr.grid.cur_row, scr.grid.cur_col) == (1, 0)
        assert ops.node_values(ui.store, n)[did].get_raw(0, 0) == "12"

        # Direct entry in A2: type '34' then Right -> commits A2='34' and moves to B2!
        await ui.type("34")
        await ui.press("right")
        assert scr.editing is False
        assert (scr.grid.cur_row, scr.grid.cur_col) == (1, 1)
        assert ops.node_values(ui.store, n)[did].get_raw(1, 0) == "34"

        # Direct entry in B2: type '56' then Up -> commits B2='56' and moves to B1!
        await ui.type("56")
        await ui.press("up")
        assert scr.editing is False
        assert (scr.grid.cur_row, scr.grid.cur_col) == (0, 1)
        assert ops.node_values(ui.store, n)[did].get_raw(1, 1) == "56"

        # Explicit edit ('i') in A1 ('12'): Left/Right/Backspace/Home/End edit text (do NOT commit/move grid)!
        await ui.press("h", "i")
        assert scr.editing is True
        await ui.press("left")
        assert scr.editing is True
        assert (scr.grid.cur_row, scr.grid.cur_col) == (0, 0)
        await ui.type("9")
        await ui.press("right", "backspace")  # '192' -> '19'
        assert scr.editing is True
        await ui.press("home")
        await ui.type("7")  # '719'
        await ui.press("end")
        await ui.type("0")  # '7190'
        await ui.press("down")  # Up/Down still commits and moves down!
        assert scr.editing is False
        assert (scr.grid.cur_row, scr.grid.cur_col) == (1, 0)
        assert ops.node_values(ui.store, n)[did].get_raw(0, 0) == "7190"

        # F2 mid-direct-entry switches off direct-entry so Left moves caret instead of committing
        await ui.press("j")  # A3
        await ui.type("45")
        await ui.press("f2", "left")
        assert scr.editing is True
        await ui.type("8")  # '485'
        await ui.press("right")  # still caret movement, not commit
        assert scr.editing is True
        await ui.press("up")  # commits A3='485' and moves up to A2
        assert scr.editing is False
        assert (scr.grid.cur_row, scr.grid.cur_col) == (1, 0)
        assert ops.node_values(ui.store, n)[did].get_raw(2, 0) == "485"

        # Formula Point mode still takes priority over Up/Down commit!
        await ui.press("l", "l")  # C2
        await ui.press("=")
        await ui.type("SUM(")
        await ui.press("up")
        assert scr.editing is True
        assert scr.pointing is True
        await ui.press("enter")
        assert scr.editing is False
        assert ops.node_values(ui.store, n)[did].get_raw(1, 2) == "=SUM(C1)"

    run_ui(store, s)


def test_tui_spreadsheet_undo_dismiss_noop_resize_and_visual_clear(store):
    n = ops.create_node(store, "UndoSheet")

    async def s(ui):
        # Create spreadsheet via 'S' + 'y', edit A1, test visual clear on undo
        await ui.press("S", "y")
        scr = ui.screen
        await ui.type("99")
        await ui.press("enter")
        assert ops.node_values(ui.store, n)[scr.field_def_id].get_raw(0, 0) == "99"

        # Start visual selection, press u -> clears visual anchor and undoes A1
        await ui.press("v", "j")
        assert scr.grid.anchor is not None
        await ui.press("u")
        assert scr.grid.anchor is None
        assert scr.field_def_id not in ops.node_values(ui.store, n)
        assert scr.grid.sheet.get_raw(0, 0) == ""
        assert ui.store.can_redo()

        # No-op narrow at MIN_COL_WIDTH must NOT wipe redo stack!
        for _ in range(3):
            await ui.press("_")  # hit MIN_COL_WIDTH
        await ui.press("u")
        assert ui.store.can_redo()
        hist_len = len(ui.store.undo_history())
        # Auto-fit twice -> second call is a no-op and must not add an undo group
        await ui.press("g", "a")
        after_first = len(ui.store.undo_history())
        await ui.press("g", "a")
        assert len(ui.store.undo_history()) == after_first
        assert after_first <= hist_len + 1

        # Undoing all the way past 'Add field' dismisses SpreadsheetScreen cleanly!
        while ui.screen is scr:
            await ui.press("u")
        assert ui.screen is not scr
        assert ops.spreadsheet_fields(ui.store, n) == []
        # Redo on TreeScreen restores the spreadsheet field!
        await ui.press("ctrl+r")
        assert len(ops.spreadsheet_fields(ui.store, n)) == 1

    run_ui(store, s)
