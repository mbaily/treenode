"""Full-screen TUI spreadsheet editor (vim-modal grid + formula bar).

Every cell edit, range clear, paste, and row/column insertion or deletion is
persisted through `ops.update_sheet` as a single undoable database action.
"""

from __future__ import annotations

from pathlib import Path

from rich.cells import cell_len, set_cell_size
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Input, Label, Static

from treenode import clipboard
from treenode.core import ops
from treenode.core.fields import Kind
from treenode.core.sheet import (
    DEFAULT_COL_WIDTH,
    MAX_COL_WIDTH,
    MAX_COLS,
    MAX_ROWS,
    MIN_COL_WIDTH,
    CellEval,
    Sheet,
    close_unmatched_parens,
    cycle_ref_at_cursor,
    format_coord,
    format_point_ref,
    formula_expects_ref,
    index_to_col,
    parse_clipboard_block,
    parse_coord,
)
from treenode.errors import ValidationError
from treenode.ui.base import BaseScreen
from treenode.ui.keymap import Match, key_token

SPREADSHEET_KEYS: dict[str, list[str]] = {
    "move_left": ["h", "left"],
    "move_down": ["j", "down"],
    "move_up": ["k", "up"],
    "move_right": ["l", "right"],
    "next_col": ["tab"],
    "prev_col": ["shift+tab"],
    "col_first": ["^", "home"],
    "col_last": ["$", "end"],
    "top": ["g g"],
    "bottom": ["G"],
    "half_page_down": ["ctrl+d"],
    "half_page_up": ["ctrl+u"],
    "page_down": ["pagedown", "ctrl+f"],
    "page_up": ["pageup", "ctrl+b"],
    "edit_cell": ["enter", "i", "f2"],
    "start_formula": ["="],
    "replace_cell": ["c"],
    "clear_cell": ["x", "delete", "backspace", "d d"],
    "visual": ["v"],
    "yank": ["y"],
    "paste": ["p"],
    "paste_clipboard": ["g p"],
    "insert_row_below": ["o"],
    "insert_row_above": ["O"],
    "insert_col_right": ["a"],
    "insert_col_left": ["A"],
    "delete_row": ["d r"],
    "delete_col": ["d c"],
    "widen_col": [">", "+"],
    "narrow_col": ["<", "_"],
    "autofit_col": ["g a"],
    "import_csv": ["I"],
    "export_csv": ["W"],
    "undo": ["u"],
    "redo": ["ctrl+r"],
    "help": ["f1", "?"],
    "back": ["q", "escape"],
}

_DIRECT_ENTRY_CHARS = frozenset("0123456789.-'")
_POINT_CONTINUE_CHARS = frozenset("),+-*/^&=<>:%")
MIN_DISPLAY_ROWS = 30
MIN_DISPLAY_COLS = 12


class _FormulaInput(Input):
    """Formula bar input that hands control/point keys directly to SpreadsheetScreen."""

    async def _on_key(self, event: events.Key) -> None:
        scr = self.screen
        if isinstance(scr, SpreadsheetScreen) and scr._handle_formula_input_key(event):
            event.stop()
            event.prevent_default()
            return
        await super()._on_key(event)


class FormulaBar(Horizontal):
    DEFAULT_CSS = """
    FormulaBar {
        height: 1;
        background: $panel;
        border-bottom: none;
    }
    FormulaBar #cell-addr {
        width: auto;
        min-width: 7;
        padding: 0 1;
        background: $primary 40%;
        color: $accent;
        text-style: bold;
    }
    FormulaBar #formula-view {
        width: 1fr;
        height: 1;
        padding: 0 1;
        color: $text;
    }
    FormulaBar #formula-input {
        width: 1fr;
        height: 1;
        border: none;
        padding: 0 1;
        background: $boost;
    }
    FormulaBar #formula-input:focus {
        border: none;
    }
    """

    def compose(self) -> ComposeResult:
        yield Label("A1", id="cell-addr")
        yield Static("", id="formula-view")
        inp = _FormulaInput(id="formula-input", select_on_focus=False)
        inp.display = False
        yield inp


class SheetGrid(Widget, can_focus=True):
    """Virtual 2D spreadsheet grid rendered with Textual's Line API."""

    DEFAULT_CSS = """
    SheetGrid {
        height: 1fr;
        width: 1fr;
        background: #000000;
    }
    SheetGrid > .sheet--header { background: $panel; color: $text-muted; text-style: bold; }
    SheetGrid > .sheet--header-active { background: $primary 40%; color: $accent; text-style: bold; }
    SheetGrid > .sheet--cursor { background: $accent 45%; color: #ffffff; text-style: bold; }
    SheetGrid > .sheet--selected { background: $secondary 35%; }
    SheetGrid > .sheet--point { background: #0e4f5c; color: #ffffff; text-style: bold underline; }
    SheetGrid > .sheet--point-range { background: #083344; color: #7dd3fc; }
    SheetGrid > .sheet--sep { color: #333333; }
    SheetGrid > .sheet--number { color: #93c5fd; }
    SheetGrid > .sheet--formula { color: #4EBF71; }
    SheetGrid > .sheet--error { color: $error; text-style: bold; }
    """
    COMPONENT_CLASSES = {
        "sheet--header", "sheet--header-active", "sheet--cursor",
        "sheet--selected", "sheet--point", "sheet--point-range",
        "sheet--sep", "sheet--number", "sheet--formula", "sheet--error",
    }

    def __init__(self, *, id: str | None = None):
        super().__init__(id=id)
        self.sheet: Sheet = Sheet.empty()
        self.evaluated: dict[str, CellEval] = {}
        self.cur_row = 0
        self.cur_col = 0
        self.scroll_row = 0
        self.scroll_col = 0
        self.num_rows = MIN_DISPLAY_ROWS
        self.num_cols = MIN_DISPLAY_COLS
        self.anchor: tuple[int, int] | None = None
        self.point_cursor: tuple[int, int] | None = None
        self.point_range: tuple[int, int, int, int] | None = None
        self.on_cursor_changed = None
        self.on_cell_activate = None
        self.on_before_click = None
        self.on_cell_click = None

    def set_sheet(self, sheet: Sheet) -> None:
        self.sheet = sheet
        self.evaluated = sheet.evaluate()
        ur, uc = sheet.used_bounds()
        self.num_rows = min(MAX_ROWS, max(MIN_DISPLAY_ROWS, ur + 10, self.cur_row + 5))
        self.num_cols = min(MAX_COLS, max(MIN_DISPLAY_COLS, uc + 4, self.cur_col + 3))
        self.cur_row = max(0, min(self.cur_row, MAX_ROWS - 1))
        self.cur_col = max(0, min(self.cur_col, MAX_COLS - 1))
        self._ensure_visible()
        self.refresh()

    @property
    def gutter_width(self) -> int:
        return max(4, len(str(self.num_rows)) + 2)

    @property
    def data_height(self) -> int:
        return max(1, self.size.height - 1)

    def selection_bounds(self) -> tuple[int, int, int, int]:
        if self.anchor is None:
            return self.cur_row, self.cur_col, self.cur_row, self.cur_col
        r1, r2 = sorted((self.anchor[0], self.cur_row))
        c1, c2 = sorted((self.anchor[1], self.cur_col))
        return r1, c1, r2, c2

    def move_to(self, row: int, col: int) -> None:
        row = max(0, min(row, MAX_ROWS - 1))
        col = max(0, min(col, MAX_COLS - 1))
        if row >= self.num_rows - 2:
            self.num_rows = min(MAX_ROWS, row + 10)
        if col >= self.num_cols - 1:
            self.num_cols = min(MAX_COLS, col + 6)
        changed = (row != self.cur_row or col != self.cur_col)
        self.cur_row = row
        self.cur_col = col
        self._ensure_visible()
        self.refresh()
        if changed and self.on_cursor_changed:
            self.on_cursor_changed()

    def move_by(self, drow: int, dcol: int) -> None:
        self.move_to(self.cur_row + drow, self.cur_col + dcol)

    def set_point_highlight(self, cursor: tuple[int, int] | None,
                            rng: tuple[int, int, int, int] | None) -> None:
        self.point_cursor = cursor
        self.point_range = rng
        if cursor is not None:
            pr, pc = cursor
            if pr >= self.num_rows - 2:
                self.num_rows = min(MAX_ROWS, pr + 10)
            if pc >= self.num_cols - 1:
                self.num_cols = min(MAX_COLS, pc + 6)
        self._ensure_visible()
        self.refresh()

    def _ensure_visible(self) -> None:
        target_r, target_c = self.point_cursor if self.point_cursor is not None else (self.cur_row, self.cur_col)
        h = self.data_height
        if target_r < self.scroll_row:
            self.scroll_row = target_r
        elif target_r >= self.scroll_row + h:
            self.scroll_row = target_r - h + 1
        avail = max(1, (self.size.width or 80) - self.gutter_width - 1)
        if target_c < self.scroll_col:
            self.scroll_col = target_c
        else:
            # Advance scroll_col until target_c fits inside avail
            while self.scroll_col < target_c:
                used = sum(self.sheet.col_width(c) + 1 for c in range(self.scroll_col, target_c + 1))
                if used <= avail:
                    break
                self.scroll_col += 1

    def on_resize(self, event: events.Resize) -> None:
        self._ensure_visible()
        self.refresh()

    def on_click(self, event: events.Click) -> None:
        gw = self.gutter_width + 1  # gutter + separator
        # Resolve clicked cell first so formula point-click can intercept before blurring edit
        clicked_col = None
        if event.x >= gw:
            x = gw
            c = self.scroll_col
            while c < self.num_cols and x < self.size.width:
                w = self.sheet.col_width(c)
                if x <= event.x < x + w + 1:
                    clicked_col = c
                    break
                x += w + 1
                c += 1
        if event.y >= 1 and clicked_col is not None:
            r = self.scroll_row + event.y - 1
            if 0 <= r < MAX_ROWS and self.on_cell_click is not None:
                if self.on_cell_click(r, clicked_col, event.shift):
                    return
        if self.on_before_click is not None:
            self.on_before_click()
        self.focus()
        if event.x < gw:
            if event.y >= 1:
                r = self.scroll_row + event.y - 1
                if 0 <= r < MAX_ROWS:
                    self.move_to(r, self.cur_col)
            return
        if clicked_col is None:
            return
        if event.y == 0:
            self.move_to(self.cur_row, clicked_col)
        else:
            r = self.scroll_row + event.y - 1
            if 0 <= r < MAX_ROWS:
                self.move_to(r, clicked_col)
                if event.chain >= 2 and self.on_cell_activate is not None:
                    self.on_cell_activate()

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self.scroll_row = max(0, self.scroll_row - 3)
        self.refresh()

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self.scroll_row = min(max(0, self.num_rows - self.data_height), self.scroll_row + 3)
        self.refresh()

    def _fit_cell(self, text: str, width: int, align_right: bool) -> str:
        clean = text.replace("\n", "↵").replace("\r", "").replace("\t", " ")
        inner = max(1, width - 2)
        if cell_len(clean) > inner:
            if inner > 1:
                clean = set_cell_size(clean, inner - 1) + "…"
            else:
                clean = set_cell_size(clean, 1)
        pad = max(0, inner - cell_len(clean))
        if align_right:
            return " " + (" " * pad) + clean + " "
        return " " + clean + (" " * pad) + " "

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        if width <= 0:
            return Strip.blank(0)
        base = self.rich_style
        hdr_style = self.get_component_rich_style("sheet--header")
        hdr_act = self.get_component_rich_style("sheet--header-active")
        cur_style = self.get_component_rich_style("sheet--cursor")
        sel_style = self.get_component_rich_style("sheet--selected")
        pt_style = self.get_component_rich_style("sheet--point")
        pt_rng_style = self.get_component_rich_style("sheet--point-range")
        sep_style = self.get_component_rich_style("sheet--sep")
        num_style = self.get_component_rich_style("sheet--number")
        f_style = self.get_component_rich_style("sheet--formula")
        err_style = self.get_component_rich_style("sheet--error")

        gw = self.gutter_width
        sr1, sc1, sr2, sc2 = self.selection_bounds()
        has_sel = self.anchor is not None
        pr = self.point_range
        pc_cur = self.point_cursor

        segs: list[Segment] = []
        used_w = 0

        if y == 0:
            # Column header row
            segs.append(Segment(" " * gw, hdr_style))
            segs.append(Segment("│", sep_style + hdr_style))
            used_w = gw + 1
            c = self.scroll_col
            while c < self.num_cols and used_w < width:
                w = self.sheet.col_width(c)
                label = index_to_col(c).center(w)
                active = (
                    (c == self.cur_col)
                    or (has_sel and sc1 <= c <= sc2)
                    or (pr is not None and pr[1] <= c <= pr[3])
                )
                st = hdr_act if active else hdr_style
                segs.append(Segment(label, st))
                segs.append(Segment("│", sep_style + hdr_style))
                used_w += w + 1
                c += 1
            return Strip(segs).crop_extend(0, width, hdr_style)

        r = self.scroll_row + y - 1
        if r >= self.num_rows:
            return Strip.blank(width, base)

        # Row number gutter
        row_active = (
            (r == self.cur_row)
            or (has_sel and sr1 <= r <= sr2)
            or (pr is not None and pr[0] <= r <= pr[2])
        )
        gst = hdr_act if row_active else hdr_style
        segs.append(Segment(f"{r + 1:>{gw - 1}} ", gst))
        segs.append(Segment("│", sep_style))
        used_w = gw + 1

        c = self.scroll_col
        while c < self.num_cols and used_w < width:
            w = self.sheet.col_width(c)
            coord = format_coord(r, c)
            ce = self.evaluated.get(coord)
            is_cur = (r == self.cur_row and c == self.cur_col)
            in_sel = has_sel and sr1 <= r <= sr2 and sc1 <= c <= sc2
            in_pt = pr is not None and pr[0] <= r <= pr[2] and pr[1] <= c <= pr[3]
            is_pt_cur = pc_cur is not None and (r, c) == pc_cur

            if ce is None:
                body = " " * w
                cell_st = base
            else:
                body = self._fit_cell(ce.display, w, align_right=ce.is_number)
                if ce.is_error:
                    cell_st = base + err_style
                elif ce.is_formula:
                    cell_st = base + f_style
                elif ce.is_number:
                    cell_st = base + num_style
                else:
                    cell_st = base

            if in_sel:
                cell_st = cell_st + sel_style
            if is_cur:
                cell_st = cell_st + cur_style
            if in_pt:
                cell_st = cell_st + pt_rng_style
            if is_pt_cur:
                cell_st = cell_st + pt_style

            segs.append(Segment(body, cell_st))
            segs.append(Segment("│", sep_style))
            used_w += w + 1
            c += 1

        return Strip(segs).crop_extend(0, width, base)


class SpreadsheetScreen(BaseScreen):
    KEYMAP = SPREADSHEET_KEYS
    SCREEN_NAME = "spreadsheet"
    SUPPORTS_COUNT = False

    def __init__(self, node_id: int, field_def_id: int):
        super().__init__()
        self.node_id = node_id
        self.field_def_id = field_def_id
        self.editing = False
        self.pointing = False
        self._direct_entry = False
        self._edit_coord: tuple[int, int] | None = None
        self._point_row = 0
        self._point_col = 0
        self._point_anchor: tuple[int, int] | None = None
        self._point_v_mode = False
        self._point_pending_g = False
        self._point_span: tuple[int, int] | None = None
        self._point_abs_mode = 0
        self._point_pre_text = ""
        self._point_pre_cursor = 0
        self._yank_block: tuple[tuple[int, int], list[list[str]]] | None = None

    def compose_body(self) -> ComposeResult:
        yield FormulaBar(id="formula-bar")
        yield SheetGrid(id="sheet-grid")

    @property
    def grid(self) -> SheetGrid:
        return self.query_one("#sheet-grid", SheetGrid)

    @property
    def formula_bar(self) -> FormulaBar:
        return self.query_one("#formula-bar", FormulaBar)

    @property
    def formula_input(self) -> Input:
        return self.query_one("#formula-input", Input)

    @property
    def text_input_active(self) -> bool:
        return self.editing or self.pointing

    def lookup_key(self, pending: list[str]) -> Match | str | None:
        if self.grid.anchor is not None and pending == ["d"]:
            m = self.keymap.lookup(pending)
            if isinstance(m, Match):
                return m
            if self.keymap.lookup(["d", "d"]) == Match("clear_cell"):
                return Match("clear_cell")
        return super().lookup_key(pending)

    def focus_main(self) -> None:
        if self.editing and not self.pointing:
            self.formula_input.focus()
        else:
            self.grid.focus()

    def _load(self) -> tuple[str, Sheet] | None:
        store = self.store
        self.node_id = store.resolve_entity_id("node", self.node_id)
        self.field_def_id = store.resolve_entity_id("field_def", self.field_def_id)
        if not store.index.is_live(self.node_id):
            return None
        node = store.get("node", self.node_id)
        if node is None:
            return None
        defs = {d.id: d for d in ops.node_fields(store, self.node_id)}
        fdef = defs.get(self.field_def_id)
        if fdef is None or fdef.kind is not Kind.SPREADSHEET:
            return None
        vals = ops.node_values(store, self.node_id)
        sheet = vals.get(self.field_def_id)
        if not isinstance(sheet, Sheet):
            sheet = Sheet.empty()
        hint = "(i/Enter: edit · =: formula · v: range · y/p: copy/paste · o/a: ins · ?: help · q: back)"
        title = f"Spreadsheet — {node['name']} · {fdef.name}   {hint}"
        return title, sheet

    def on_mount(self) -> None:
        super().on_mount()
        self.grid.on_cursor_changed = self._refresh_bars
        self.grid.on_before_click = self._commit_if_editing
        self.grid.on_cell_click = self._on_grid_cell_click
        self.grid.on_cell_activate = lambda: self.invoke(self._begin_edit)
        self.reload()
        self.grid.focus()

    def _on_grid_cell_click(self, row: int, col: int, shift: bool) -> bool:
        """When editing a formula in a ref position, clicking a cell picks it."""
        if not self.editing:
            return False
        inp = self.formula_input
        if not inp.value.startswith("="):
            return False
        if self.pointing:
            if shift:
                if self._point_anchor is None:
                    self._point_anchor = (self._point_row, self._point_col)
            else:
                self._point_anchor = None
            self._point_row, self._point_col = row, col
            self._update_point_ref()
            return True
        if formula_expects_ref(inp.value, inp.cursor_position):
            self._enter_point(target=(row, col))
            return True
        return False

    def _commit_if_editing(self) -> None:
        if self.editing:
            self.invoke(self._commit_edit, 0, 0)

    def on_screen_resume(self) -> None:
        self.reload()
        self.focus_main()

    def on_external_change(self) -> None:
        if not self.editing:
            self.reload()
        self.update_info()

    def reload(self) -> None:
        loaded = self._load()
        if loaded is None:
            self.dismiss(None)
            return
        title, sheet = loaded
        self.set_title(title)
        self.grid.set_sheet(sheet)
        self._refresh_bars()

    def _refresh_bars(self) -> None:
        g = self.grid
        r1, c1, r2, c2 = g.selection_bounds()
        if g.anchor is not None and (r1 != r2 or c1 != c2):
            addr = f"{format_coord(r1, c1)}:{format_coord(r2, c2)}"
        else:
            addr = format_coord(g.cur_row, g.cur_col)
        self.query_one("#cell-addr", Label).update(Text(addr))

        cur_coord = format_coord(g.cur_row, g.cur_col)
        ce = g.evaluated.get(cur_coord)
        fv = self.query_one("#formula-view", Static)
        if ce is None:
            fv.update(Text("(empty)", style="dim italic"))
        elif ce.is_formula:
            t = Text(ce.raw)
            t.append("   →  ", style="dim")
            t.append(ce.display, style="bold red" if ce.is_error else "bold green")
            fv.update(t)
        else:
            fv.update(Text(ce.raw))

        # Update status info with selection stats if range selected
        self.update_info()

    def info_text(self) -> str:
        parts: list[str] = []
        g = self.grid
        if self.pointing:
            ref = format_point_ref(
                self._point_row, self._point_col,
                self._point_anchor[0] if self._point_anchor else None,
                self._point_anchor[1] if self._point_anchor else None,
                self._point_abs_mode,
            )
            parts.append(f"-- POINT {ref} (v/Shift+Arrows: range · F4: $ · Enter: commit) --")
        elif self.editing:
            parts.append("-- EDIT (Up/Down or Ctrl+p: pick ref · F4: $) --")
        elif g.anchor is not None:
            r1, c1, r2, c2 = g.selection_bounds()
            stats = g.sheet.selection_stats(g.evaluated, r1, c1, r2, c2)
            seg = f"-- RANGE {format_coord(r1, c1)}:{format_coord(r2, c2)} ({stats['count']} cells"
            if stats["sum"] is not None:
                seg += f" · sum={stats['sum']} · avg={stats['avg']}"
            seg += ") --"
            parts.append(seg)
        parts.append(g.sheet.summary())
        return "  ".join([*parts, super().info_text()])

    def _save(self, new_sheet: Sheet, label: str, flash: str | None = None) -> None:
        ops.update_sheet(self.store, self.node_id, self.field_def_id, new_sheet, label=label)
        self.grid.set_sheet(new_sheet)
        self._refresh_bars()
        if flash:
            self.flash(flash)

    # ---- inline formula-bar editing -----------------------------------------

    def _begin_edit(self, initial: str | None = None, *, direct: bool = False) -> None:
        if self.store.readonly:
            raise ValidationError("database is read-only")
        g = self.grid
        g.anchor = None
        self.editing = True
        self._direct_entry = direct
        self._edit_coord = (g.cur_row, g.cur_col)
        val = g.sheet.get_raw(g.cur_row, g.cur_col) if initial is None else initial
        inp = self.formula_input
        inp.value = val
        inp.cursor_position = len(val)
        self.query_one("#formula-view", Static).display = False
        inp.display = True
        self.formula_bar.add_class("-editing")
        inp.focus()
        self.update_info()

    def _end_edit(self, *, commit: bool, move: tuple[int, int] | None = None) -> None:
        if not self.editing:
            return
        self._exit_point(restore=False, refocus_input=False)
        coord = self._edit_coord
        raw = self.formula_input.value
        if commit:
            raw = close_unmatched_parens(raw)
        self.editing = False
        self._direct_entry = False
        self._edit_coord = None
        self.formula_input.display = False
        self.query_one("#formula-view", Static).display = True
        self.formula_bar.remove_class("-editing")
        self.grid.focus()
        if commit and coord is not None:
            r, c = coord
            old = self.grid.sheet.get_raw(r, c)
            if raw != old:
                cstr = format_coord(r, c)
                label = f"Set {cstr}" if raw else f"Clear {cstr}"
                new_sheet = self.grid.sheet.set_cell(r, c, raw)
                self._save(new_sheet, label)
        if move is not None:
            self.grid.move_by(move[0], move[1])
        self._refresh_bars()

    def _commit_edit(self, drow: int = 0, dcol: int = 0) -> None:
        self._end_edit(commit=True, move=(drow, dcol) if (drow or dcol) else None)

    # ---- formula Point / reference-pick mode --------------------------------

    def _enter_point(self, *, drow: int = 0, dcol: int = 0,
                     target: tuple[int, int] | None = None) -> None:
        if not self.editing:
            return
        inp = self.formula_input
        if not inp.value.startswith("="):
            return
        self._point_pre_text = inp.value
        self._point_pre_cursor = inp.cursor_position
        base_r, base_c = self._edit_coord or (self.grid.cur_row, self.grid.cur_col)
        if target is not None:
            pr, pc = target
        else:
            pr = max(0, min(MAX_ROWS - 1, base_r + drow))
            pc = max(0, min(MAX_COLS - 1, base_c + dcol))
        self._point_row = pr
        self._point_col = pc
        self._point_anchor = None
        self._point_v_mode = False
        self._point_pending_g = False
        self._point_abs_mode = 0
        pos = inp.cursor_position
        self._point_span = (pos, pos)
        self.pointing = True
        self._update_point_ref()
        self.grid.focus()

    def _update_point_ref(self) -> None:
        if not self.pointing or self._point_span is None:
            return
        inp = self.formula_input
        start, end = self._point_span
        ar, ac = self._point_anchor if self._point_anchor is not None else (self._point_row, self._point_col)
        ref = format_point_ref(
            self._point_row, self._point_col,
            ar if self._point_anchor is not None else None,
            ac if self._point_anchor is not None else None,
            self._point_abs_mode,
        )
        inp.value = inp.value[:start] + ref + inp.value[end:]
        new_end = start + len(ref)
        self._point_span = (start, new_end)
        inp.cursor_position = new_end
        lo_r, hi_r = sorted((ar, self._point_row))
        lo_c, hi_c = sorted((ac, self._point_col))
        self.grid.set_point_highlight((self._point_row, self._point_col), (lo_r, lo_c, hi_r, hi_c))
        self.update_info()

    def _exit_point(self, *, restore: bool, refocus_input: bool = True) -> None:
        if not self.pointing:
            return
        self.pointing = False
        self._point_anchor = None
        self._point_v_mode = False
        self._point_pending_g = False
        self._point_span = None
        self.grid.set_point_highlight(None, None)
        if restore:
            inp = self.formula_input
            inp.value = self._point_pre_text
            inp.cursor_position = self._point_pre_cursor
        if refocus_input and self.editing:
            self.formula_input.focus()
        self.update_info()

    def _point_jump(self, target_r: int, target_c: int, *, extend: bool = False) -> None:
        if extend:
            if self._point_anchor is None:
                self._point_anchor = (self._point_row, self._point_col)
        elif not self._point_v_mode:
            self._point_anchor = None
        self._point_row = max(0, min(MAX_ROWS - 1, target_r))
        self._point_col = max(0, min(MAX_COLS - 1, target_c))
        self._update_point_ref()

    def _point_move(self, drow: int, dcol: int, *, extend: bool = False) -> None:
        self._point_jump(self._point_row + drow, self._point_col + dcol, extend=extend)

    def _handle_formula_input_key(self, event: events.Key) -> bool:
        """Intercept control/point keys directly on _FormulaInput before Input handles them."""
        if not self.editing:
            return False
        k = event.key
        if k == "escape":
            self._end_edit(commit=False)
            return True
        if k == "enter":
            self.invoke(self._commit_edit, 1, 0)
            return True
        if k == "tab":
            self.invoke(self._commit_edit, 0, 1)
            return True
        if k == "shift+tab":
            self.invoke(self._commit_edit, 0, -1)
            return True
        inp = self.formula_input
        is_formula = inp.value.startswith("=")
        if is_formula:
            if k == "ctrl+p":
                self._enter_point(drow=0, dcol=0)
                return True
            if k in ("up", "down", "shift+up", "shift+down") and formula_expects_ref(inp.value, inp.cursor_position):
                dr = -1 if "up" in k else 1
                self._enter_point(drow=dr, dcol=0)
                return True
            if k == "f4":
                cycled = cycle_ref_at_cursor(inp.value, inp.cursor_position)
                if cycled is not None:
                    inp.value, inp.cursor_position = cycled
                return True
        if k == "f2":
            # Toggle direct-entry mode off so Left/Right move the text caret
            self._direct_entry = False
            return True
        if k == "up":
            self.invoke(self._commit_edit, -1, 0)
            return True
        if k == "down":
            self.invoke(self._commit_edit, 1, 0)
            return True
        if self._direct_entry and not is_formula:
            if k == "left":
                self.invoke(self._commit_edit, 0, -1)
                return True
            if k == "right":
                self.invoke(self._commit_edit, 0, 1)
                return True
        return False

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "formula-input" and self.editing:
            event.stop()
            self.invoke(self._commit_edit, 1, 0)
            return
        super().on_input_submitted(event)

    async def on_key(self, event: events.Key) -> None:
        if self.pointing:
            event.stop()
            event.prevent_default()
            k = event.key
            tok = key_token(event)
            if k == "escape":
                self._exit_point(restore=True, refocus_input=True)
                return
            if k == "enter":
                self.invoke(self._commit_edit, 1, 0)
                return
            if k == "tab":
                self.invoke(self._commit_edit, 0, 1)
                return
            if k == "shift+tab":
                self.invoke(self._commit_edit, 0, -1)
                return
            if k == "ctrl+p":
                self._exit_point(restore=False, refocus_input=True)
                return
            if k == "f4":
                self._point_abs_mode = (self._point_abs_mode + 1) % 4
                self._update_point_ref()
                return
            if tok == "g":
                if self._point_pending_g:
                    self._point_pending_g = False
                    self._point_jump(0, self._point_col)
                else:
                    self._point_pending_g = True
                return
            self._point_pending_g = False
            if tok == "v":
                if self._point_v_mode:
                    self._point_v_mode = False
                    self._point_anchor = None
                else:
                    self._point_v_mode = True
                    self._point_anchor = (self._point_row, self._point_col)
                self._update_point_ref()
                return
            if k in ("up", "k"):
                self._point_move(-1, 0)
                return
            if k in ("down", "j"):
                self._point_move(1, 0)
                return
            if k in ("left", "h"):
                self._point_move(0, -1)
                return
            if k in ("right", "l"):
                self._point_move(0, 1)
                return
            if k == "shift+up":
                self._point_move(-1, 0, extend=True)
                return
            if k == "shift+down":
                self._point_move(1, 0, extend=True)
                return
            if k == "shift+left":
                self._point_move(0, -1, extend=True)
                return
            if k == "shift+right":
                self._point_pending_g = False
                self._point_move(0, 1, extend=True)
                return
            if k in ("ctrl+up", "ctrl+down", "ctrl+left", "ctrl+right",
                     "ctrl+shift+up", "ctrl+shift+down", "ctrl+shift+left", "ctrl+shift+right"):
                self._point_pending_g = False
                dr = -1 if "up" in k else (1 if "down" in k else 0)
                dc = -1 if "left" in k else (1 if "right" in k else 0)
                tr, tc = self.grid.sheet.jump_edge(self._point_row, self._point_col, dr, dc)
                self._point_jump(tr, tc, extend="shift" in k)
                return
            if k == "ctrl+d":
                self._point_pending_g = False
                self._point_move(max(1, self.grid.data_height // 2), 0)
                return
            if k == "ctrl+u":
                self._point_pending_g = False
                self._point_move(-max(1, self.grid.data_height // 2), 0)
                return
            if k == "pagedown":
                self._point_pending_g = False
                self._point_move(self.grid.data_height, 0)
                return
            if k == "pageup":
                self._point_move(-self.grid.data_height, 0)
                return
            if tok == "G":
                ur, _ = self.grid.sheet.used_bounds()
                self._point_jump(max(0, ur - 1), self._point_col)
                return
            if tok == "^" or k == "home":
                self._point_jump(self._point_row, 0)
                return
            if tok == "$" or k == "end":
                _, uc = self.grid.sheet.used_bounds()
                self._point_jump(self._point_row, max(0, uc - 1))
                return
            if tok in _POINT_CONTINUE_CHARS or (event.is_printable and event.character):
                ch = event.character or tok
                self._exit_point(restore=False, refocus_input=True)
                inp = self.formula_input
                pos = inp.cursor_position
                inp.value = inp.value[:pos] + ch + inp.value[pos:]
                inp.cursor_position = pos + len(ch)
                return
            return
        if self.editing:
            if self._handle_formula_input_key(event):
                event.stop()
                event.prevent_default()
            return
        if self.prompting or self._confirm_future is not None:
            return
        tok = key_token(event)
        if not self._pending and tok in _DIRECT_ENTRY_CHARS:
            event.stop()
            event.prevent_default()
            self.invoke(self._begin_direct_edit, tok)
            return

    def _begin_direct_edit(self, initial: str) -> None:
        self._begin_edit(initial, direct=True)

    # ---- navigation actions -------------------------------------------------

    def do_move_left(self) -> None:
        self.grid.move_by(0, -1)

    def do_move_down(self) -> None:
        self.grid.move_by(1, 0)

    def do_move_up(self) -> None:
        self.grid.move_by(-1, 0)

    def do_move_right(self) -> None:
        self.grid.move_by(0, 1)

    def do_next_col(self) -> None:
        self.grid.move_by(0, 1)

    def do_prev_col(self) -> None:
        self.grid.move_by(0, -1)

    def do_col_first(self) -> None:
        self.grid.move_to(self.grid.cur_row, 0)

    def do_col_last(self) -> None:
        _, uc = self.grid.sheet.used_bounds()
        self.grid.move_to(self.grid.cur_row, max(0, uc - 1))

    def do_top(self) -> None:
        self.grid.move_to(0, 0)

    def do_bottom(self) -> None:
        ur, _ = self.grid.sheet.used_bounds()
        self.grid.move_to(max(0, ur - 1), self.grid.cur_col)

    def do_half_page_down(self) -> None:
        self.grid.move_by(max(1, self.grid.data_height // 2), 0)

    def do_half_page_up(self) -> None:
        self.grid.move_by(-max(1, self.grid.data_height // 2), 0)

    def do_page_down(self) -> None:
        self.grid.move_by(self.grid.data_height, 0)

    def do_page_up(self) -> None:
        self.grid.move_by(-self.grid.data_height, 0)

    # ---- editing actions ----------------------------------------------------

    def do_edit_cell(self) -> None:
        self._begin_edit()

    def do_start_formula(self) -> None:
        self._begin_edit("=")

    def do_replace_cell(self) -> None:
        self._begin_edit("")

    def do_clear_cell(self) -> None:
        g = self.grid
        r1, c1, r2, c2 = g.selection_bounds()
        new_sheet = g.sheet.clear_range(r1, c1, r2, c2)
        g.anchor = None
        if new_sheet.cells != g.sheet.cells:
            span = (f"{format_coord(r1, c1)}:{format_coord(r2, c2)}"
                    if (r1 != r2 or c1 != c2) else format_coord(r1, c1))
            self._save(new_sheet, f"Clear {span}", f"cleared {span}")
        else:
            self._refresh_bars()

    def do_visual(self) -> None:
        g = self.grid
        if g.anchor is not None:
            g.anchor = None
        else:
            g.anchor = (g.cur_row, g.cur_col)
        g.refresh()
        self._refresh_bars()

    def do_yank(self) -> None:
        g = self.grid
        r1, c1, r2, c2 = g.selection_bounds()
        block = g.sheet.copy_range(r1, c1, r2, c2)
        self._yank_block = ((r1, c1), block)
        # Copy evaluated display values as TSV to system clipboard
        tsv_rows = []
        for r in range(r1, r2 + 1):
            row_cells = []
            for c in range(c1, c2 + 1):
                ce = g.evaluated.get(format_coord(r, c))
                row_cells.append(ce.display if ce is not None else "")
            tsv_rows.append("\t".join(row_cells))
        self.tapp.copy_to_system("\n".join(tsv_rows))
        g.anchor = None
        g.refresh()
        span = (f"{format_coord(r1, c1)}:{format_coord(r2, c2)}"
                if (r1 != r2 or c1 != c2) else format_coord(r1, c1))
        self.flash(f"yanked {span}")
        self._refresh_bars()

    def do_paste(self) -> None:
        if self._yank_block is None:
            raise ValidationError("nothing yanked")
        src_origin, block = self._yank_block
        g = self.grid
        r1, c1, r2, c2 = g.selection_bounds()
        has_range = g.anchor is not None and (r1 != r2 or c1 != c2)
        g.anchor = None
        if has_range:
            new_sheet = g.sheet.paste_block(r1, c1, block, src_origin=src_origin, dest_end=(r2, c2))
            dest = f"{format_coord(r1, c1)}:{format_coord(r2, c2)}"
        else:
            new_sheet = g.sheet.paste_block(g.cur_row, g.cur_col, block, src_origin=src_origin)
            dest = format_coord(g.cur_row, g.cur_col)
        self._save(new_sheet, f"Paste at {dest}", f"pasted at {dest}")

    def _paste_external_text(self, text: str) -> None:
        block = parse_clipboard_block(text)
        if not block:
            raise ValidationError("clipboard is empty")
        g = self.grid
        r1, c1, r2, c2 = g.selection_bounds()
        has_range = g.anchor is not None and (r1 != r2 or c1 != c2)
        g.anchor = None
        if has_range:
            new_sheet = g.sheet.paste_block(r1, c1, block, dest_end=(r2, c2))
            dest = f"{format_coord(r1, c1)}:{format_coord(r2, c2)}"
        else:
            new_sheet = g.sheet.paste_block(g.cur_row, g.cur_col, block)
            dest = format_coord(g.cur_row, g.cur_col)
        rows = len(block)
        cols = max((len(r) for r in block), default=0)
        self._save(new_sheet, f"Paste clipboard at {dest}", f"pasted {rows}×{cols} at {dest}")

    def do_paste_clipboard(self) -> None:
        self._paste_external_text(clipboard.paste())

    def on_paste(self, event: events.Paste) -> None:
        """Terminal bracketed paste (works over SSH): paste TSV/lines into grid in Normal mode."""
        if self.editing or self.pointing or self.prompting or self._confirm_future is not None:
            return
        event.stop()
        event.prevent_default()
        self.invoke(self._paste_external_text, event.text)

    # ---- structural row/column actions --------------------------------------

    def do_insert_row_below(self) -> None:
        at = self.grid.cur_row + 1
        new_sheet = self.grid.sheet.insert_row(at)
        self.grid.anchor = None
        self._save(new_sheet, f"Insert row {at + 1}", f"inserted row {at + 1}")
        self.grid.move_to(at, self.grid.cur_col)

    def do_insert_row_above(self) -> None:
        at = self.grid.cur_row
        new_sheet = self.grid.sheet.insert_row(at)
        self.grid.anchor = None
        self._save(new_sheet, f"Insert row {at + 1}", f"inserted row {at + 1}")

    def do_delete_row(self) -> None:
        at = self.grid.cur_row
        new_sheet = self.grid.sheet.delete_row(at)
        self.grid.anchor = None
        self._save(new_sheet, f"Delete row {at + 1}", f"deleted row {at + 1}")

    def do_insert_col_right(self) -> None:
        at = self.grid.cur_col + 1
        new_sheet = self.grid.sheet.insert_col(at)
        self.grid.anchor = None
        self._save(new_sheet, f"Insert column {index_to_col(at)}", f"inserted column {index_to_col(at)}")
        self.grid.move_to(self.grid.cur_row, at)

    def do_insert_col_left(self) -> None:
        at = self.grid.cur_col
        new_sheet = self.grid.sheet.insert_col(at)
        self.grid.anchor = None
        self._save(new_sheet, f"Insert column {index_to_col(at)}", f"inserted column {index_to_col(at)}")

    def do_delete_col(self) -> None:
        at = self.grid.cur_col
        name = index_to_col(at)
        new_sheet = self.grid.sheet.delete_col(at)
        self.grid.anchor = None
        self._save(new_sheet, f"Delete column {name}", f"deleted column {name}")

    def do_widen_col(self) -> None:
        c = self.grid.cur_col
        cur_w = self.grid.sheet.col_width(c)
        w = min(MAX_COL_WIDTH, cur_w + 2)
        if w != cur_w:
            self._save(self.grid.sheet.set_col_width(c, w), f"Resize column {index_to_col(c)}")

    def do_narrow_col(self) -> None:
        c = self.grid.cur_col
        cur_w = self.grid.sheet.col_width(c)
        w = max(MIN_COL_WIDTH, cur_w - 2)
        if w != cur_w:
            self._save(self.grid.sheet.set_col_width(c, w), f"Resize column {index_to_col(c)}")

    def do_autofit_col(self) -> None:
        c = self.grid.cur_col
        best = max(len(index_to_col(c)) + 2, 6)
        for coord, ce in self.grid.evaluated.items():
            _, cc = parse_coord(coord)
            if cc == c:
                best = max(best, cell_len(ce.display.replace("\n", "↵").replace("\t", " ")) + 2)
        w = max(MIN_COL_WIDTH, min(MAX_COL_WIDTH, best))
        if w != self.grid.sheet.col_width(c):
            self._save(self.grid.sheet.set_col_width(c, w), f"Auto-fit column {index_to_col(c)}",
                       f"column {index_to_col(c)} width = {w}")

    # ---- CSV import/export --------------------------------------------------

    async def do_import_csv(self) -> None:
        raw = await self.ask("Import CSV file:")
        if not raw or not raw.strip():
            return
        path = Path(raw.strip()).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as e:
            raise ValidationError(str(e)) from e
        new_sheet = Sheet.from_csv(text)
        self._save(new_sheet, f"Import CSV {path.name}", f"imported {new_sheet.summary()}")

    async def do_export_csv(self) -> None:
        raw = await self.ask("Export CSV file:")
        if not raw or not raw.strip():
            return
        path = Path(raw.strip()).expanduser()
        if path.is_file() and not await self.confirm(f"Overwrite {path}?"):
            return
        try:
            path.write_text(self.grid.sheet.to_csv(evaluated=True), encoding="utf-8")
        except OSError as e:
            raise ValidationError(str(e)) from e
        self.flash(f"exported CSV to {path}")

    # ---- undo / back --------------------------------------------------------

    def do_undo(self) -> None:
        label = self.store.undo()
        self.grid.anchor = None
        self.flash(f"undid: {label}" if label else "nothing to undo")
        self.reload()

    def do_redo(self) -> None:
        label = self.store.redo()
        self.grid.anchor = None
        self.flash(f"redid: {label}" if label else "nothing to redo")
        self.reload()

    def do_back(self) -> None:
        if self.grid.anchor is not None:
            self.grid.anchor = None
            self.grid.refresh()
            self._refresh_bars()
            return
        self.dismiss(None)
