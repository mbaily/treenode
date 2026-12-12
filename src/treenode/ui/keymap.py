"""Vim-style key sequences (SPEC §14).

A *sequence* is a space-separated string of key tokens, e.g. "d d", "g g",
"ctrl+r", "m <letter>". A token is the typed character for printable keys
(so "J", ">", "#"), "space" for the space bar, or Textual's key name
("up", "enter", "escape", "ctrl+r", "f1"...). "<letter>" matches any single
ASCII letter and passes it to the action as its argument.

Each screen declares a KEYMAP {action_id: [sequences]}. The user's config
`keybindings` overrides it by action id: "screen.action" (e.g.
"tree.delete") or plain "action" (applies to every screen having it).
"""

from dataclasses import dataclass

from textual import events

LETTER = "<letter>"


def key_token(event: events.Key) -> str:
    ch = event.character
    if event.is_printable and ch:
        return "space" if ch == " " else ch
    return event.key


@dataclass(frozen=True, slots=True)
class Match:
    action: str
    arg: str | None = None


class Keymap:
    def __init__(self, bindings: dict[str, list[str]]):
        self.bindings = {a: list(seqs) for a, seqs in bindings.items()}
        self._seqs: list[tuple[tuple[str, ...], str]] = []
        for action, seqs in self.bindings.items():
            for s in seqs:
                self._seqs.append((tuple(s.split()), action))

    @classmethod
    def build(cls, defaults: dict[str, list[str]], screen: str,
              overrides: dict[str, list[str]] | None) -> "Keymap":
        b = {a: list(s) for a, s in defaults.items()}
        for key, seqs in (overrides or {}).items():
            scope, _, action = key.rpartition(".")
            if scope and scope != screen:
                continue
            if action in b and isinstance(seqs, list):
                b[action] = [str(s) for s in seqs]
        return cls(b)

    def lookup(self, pending: list[str]) -> Match | str | None:
        """Match for a complete sequence, "prefix" if more keys could complete
        one, else None."""
        n = len(pending)
        prefix = False
        for seq, action in self._seqs:
            if len(seq) < n:
                continue
            ok = True
            arg = None
            for want, got in zip(seq, pending):
                if want == LETTER:
                    if len(got) == 1 and got.isascii() and got.isalpha():
                        arg = got
                    else:
                        ok = False
                        break
                elif want != got:
                    ok = False
                    break
            if not ok:
                continue
            if len(seq) == n:
                return Match(action, arg)
            prefix = True
        return "prefix" if prefix else None

    def describe(self, action: str) -> str:
        return ", ".join(self.bindings.get(action, []))


# ---- default keymaps ---------------------------------------------------------

TREE_KEYS: dict[str, list[str]] = {
    "cursor_down": ["j", "down"],
    "cursor_up": ["k", "up"],
    "collapse_or_parent": ["left"],
    "go_parent": ["h"],
    "expand_or_child": ["l", "right"],
    "prev_sibling": ["{"],
    "next_sibling": ["}"],
    "first_sibling": ["^", "0"],
    "last_sibling": ["$"],
    "top": ["g g", "home"],
    "bottom": ["G", "end"],
    "viewport_top": ["H"],
    "viewport_bottom": ["L"],
    "center_cursor": ["z z"],
    "cursor_to_top": ["z t"],
    "cursor_to_bottom": ["z b"],
    "scroll_down": ["ctrl+e"],
    "scroll_up": ["ctrl+y"],
    "half_page_down": ["ctrl+d"],
    "half_page_up": ["ctrl+u"],
    "page_down": ["pagedown", "ctrl+f"],
    "page_up": ["pageup", "ctrl+b"],
    "search_forward": ["/"],
    "search_backward": ["?"],
    "search_next": ["n"],
    "search_prev": ["N"],
    "fuzzy_find": ["ctrl+p"],
    "grep": ["g /"],
    "tree_filter": ["f"],
    "toggle_incomplete_filter": ["g o"],
    "search_incomplete": ["g O"],
    "command": [":"],
    "add_sibling_below": ["o"],
    "add_sibling_above": ["O"],
    "add_child": ["a"],
    "add_child_typed": ["A"],
    "fill_series": ["+"],
    "fill_series_preview": ["g +"],
    "rename": ["i", "r", "enter"],
    "details": ["e"],
    "follow_node_link": ["g d"],
    "toggle_checkbox": ["c"],
    "spreadsheet": ["S"],
    "view_notes": ["v"],
    "edit_notes": ["E"],
    "edit_in_editor": ["ctrl+g"],
    "edit_subtree_notes": ["g n"],
    "change_type": ["T"],
    "edit_tags": ["#"],
    "toggle_select": ["space"],
    "visual": ["V"],
    "select_subtree": ["*"],
    "select_all": ["g a"],
    "invert_selection": ["g i"],
    "escape": ["escape"],
    "delete": ["d d"],
    "delete_field": ["d f"],
    "add_node_link": ["g L"],
    "cut": ["x"],
    "yank": ["Y", "y y"],
    "paste_sibling": ["p"],
    "paste_sibling_above": ["P"],
    "paste_child": ["g P"],
    "paste_clipboard": ["g p"],
    "paste_clipboard_sibling": ["g v"],
    "paste_clipboard_sibling_above": ["g V"],
    "move_to": ["M"],
    "move_down": ["J"],
    "move_up": ["K"],
    "indent": [">"],
    "outdent": ["<"],
    "repeat": ["."],
    "fold_toggle": ["z a"],
    "fold_open": ["z o"],
    "fold_close": ["z c"],
    "fold_open_subtree": ["z O"],
    "fold_close_subtree": ["z C"],
    "fold_open_all": ["z R"],
    "fold_close_all": ["z M"],
    "hoist": ["g h"],
    "unhoist": ["g u"],
    "set_mark": ["m <letter>"],
    "jump_mark": ["' <letter>", "` <letter>"],
    "jump_back": ["ctrl+o"],
    "jump_forward": ["tab"],
    "type_tree": ["g t"],
    "branches": ["g b"],
    "snapshots": ["g s"],
    "db_snapshots": ["g S"],
    "event_log": ["g l"],
    "sync_now": ["g y"],
    "planner": ["g r"],
    "favourites": ["g f"],
    "pinned_searches": ["g F"],
    "undo": ["u"],
    "redo": ["ctrl+r"],
    "help": ["f1"],
    "quit": ["Z Z", "Z Q"],
}

TREE_DESCRIPTIONS: dict[str, str] = {
    "cursor_down": "cursor down", "cursor_up": "cursor up",
    "collapse_or_parent": "collapse / go to parent", "go_parent": "go to parent (keeps it expanded)",
    "expand_or_child": "expand / first child",
    "prev_sibling": "previous sibling", "next_sibling": "next sibling",
    "first_sibling": "first sibling", "last_sibling": "last sibling",
    "top": "top (or [count]gg row)", "bottom": "bottom (or [count]G row)",
    "viewport_top": "cursor to top of viewport", "viewport_bottom": "cursor to bottom of viewport",
    "center_cursor": "center cursor in viewport",
    "cursor_to_top": "scroll cursor to top of viewport",
    "cursor_to_bottom": "scroll cursor to bottom of viewport",
    "scroll_down": "scroll viewport down", "scroll_up": "scroll viewport up",
    "half_page_down": "half page down",
    "half_page_up": "half page up", "page_down": "page down", "page_up": "page up",
    "search_forward": "search names forward", "search_backward": "search names backward",
    "search_next": "next match", "search_prev": "previous match",
    "fuzzy_find": "fuzzy find by path",
    "grep": "full-text search (names, notes & text fields)",
    "tree_filter": "live hierarchical tree filter (v2 query)", "command": "command palette",
    "toggle_incomplete_filter": "toggle the incomplete-items tree filter",
    "search_incomplete": "show incomplete items in a flat results list",
    "add_sibling_below": "add sibling below", "add_sibling_above": "add sibling above",
    "add_child": "add child", "add_child_typed": "add child (choose type)",
    "fill_series": "fill series: add sibling below continuing the name (date, number...)",
    "fill_series_preview": "fill with a preview: step, today, up to today, several, edit, or carry uncompleted (ctrl+r)",
    "rename": "rename", "details": "details screen",
    "follow_node_link": "follow a link field on the highlighted node (picker if several)",
    "toggle_checkbox": "toggle checkbox on current node",
    "spreadsheet": "open spreadsheet on current node",
    "view_notes": "view notes as Markdown",
    "edit_notes": "edit notes in $EDITOR",
    "edit_in_editor": "edit name, tags, notes & text fields in $EDITOR",
    "edit_subtree_notes": "edit names & notes of the whole subtree in $EDITOR (one doc)",
    "toggle_toc": "toggle table of contents",
    "jump_heading": "jump to heading (picker)",
    "follow_link": "follow link (picker)",
    "backlinks": "show backlinks to this node",
    "goto_tree": "jump to this node in tree",
    "edit": "edit in $EDITOR",
    "back": "close / go back",
    "move_left": "move cell cursor left",
    "move_down": "move cell cursor down",
    "move_up": "move cell cursor up",
    "move_right": "move cell cursor right",
    "next_col": "next column",
    "prev_col": "previous column",
    "col_first": "first column (A)",
    "col_last": "last used column",
    "edit_cell": "edit current cell",
    "start_formula": "start typing a formula (=)",
    "replace_cell": "replace cell content",
    "clear_cell": "clear cell or selected range (d in visual)",
    "insert_row_below": "insert row below",
    "insert_row_above": "insert row above",
    "insert_col_right": "insert column right",
    "insert_col_left": "insert column left",
    "delete_row": "delete current row",
    "delete_col": "delete current column",
    "widen_col": "widen current column",
    "narrow_col": "narrow current column",
    "autofit_col": "auto-fit current column width",
    "import_csv": "import CSV file into sheet",
    "export_csv": "export sheet to CSV file",
    "move_field": "move field to another node",
    "change_type": "change type",
    "edit_tags": "edit manual tags", "toggle_favourite": "star/unstar node", "toggle_select": "toggle selection",
    "visual": "visual (range) select", "select_subtree": "select subtree",
    "select_all": "select all visible", "invert_selection": "invert selection",
    "escape": "end visual / clear selection / clear tree filter", "delete": "delete to trash (d in visual; p/P to paste)",
    "delete_field": "delete custom field on selection",
    "add_node_link": "add a node link field between two selected nodes",
    "cut": "cut (for move)", "yank": "yank (y in visual; copy & clipboard)",
    "paste_sibling": "paste as siblings below", "paste_sibling_above": "paste as siblings above",
    "paste_child": "paste as children",
    "paste_clipboard": "paste clipboard text as children",
    "paste_clipboard_sibling": "paste clipboard text as siblings below",
    "paste_clipboard_sibling_above": "paste clipboard text as siblings above",
    "move_to": "move to (picker); 2 selected: first selected into the other (s swap, enter move, p picker)",
    "move_down": "move down among siblings", "move_up": "move up among siblings",
    "indent": "indent", "outdent": "outdent",
    "repeat": "repeat last tree edit (supports count)",
    "fold_toggle": "toggle fold",
    "fold_open": "open fold", "fold_close": "close fold",
    "fold_open_subtree": "open all folds under cursor", "fold_close_subtree": "close all folds under cursor",
    "fold_open_all": "open all folds",
    "fold_close_all": "close all folds", "hoist": "hoist (zoom into) node",
    "unhoist": "un-hoist one level", "set_mark": "set bookmark letter",
    "jump_mark": "jump to bookmark letter", "jump_back": "jump back",
    "jump_forward": "jump forward", "type_tree": "type tree",
    "branches": "node branches (switch/create/diff/promote)",
    "snapshots": "node snapshots (take/diff/restore)",
    "db_snapshots": "whole-database snapshots",
    "event_log": "event log (all sessions)",
    "sync_now": "sync with remote server",
    "planner": "batch planner",
    "favourites": "open a favourite as a hoisted list",
    "pinned_searches": "open a pinned search in its saved view",
    "cycle_source": "cycle source filter (all / tui / web)",
    "toggle_node_scope": "toggle node filter vs all events",
    "load_more": "load older events",
    "undo": "undo",
    "redo": "redo", "help": "help", "quit": "quit",
    "query_filter": "filter tags by node query",
    "saved_filter": "filter tags by saved search",
    "save_filter": "save current node query filter",
    "clear_query": "clear node query filter",
    "refine_query": "edit / refine current query",
    "open_tags": "open Tags browser scoped to this query",
    "filter_tree": "filter main tree with this query",
}

LIST_KEYS: dict[str, list[str]] = {
    "cursor_down": ["j", "down"],
    "cursor_up": ["k", "up"],
    "top": ["g g", "home"],
    "bottom": ["G", "end"],
    "center_cursor": ["z z"],
    "cursor_to_top": ["z t"],
    "cursor_to_bottom": ["z b"],
    "scroll_down": ["ctrl+e"],
    "scroll_up": ["ctrl+y"],
    "half_page_down": ["ctrl+d"],
    "half_page_up": ["ctrl+u"],
    "page_down": ["pagedown", "ctrl+f"],
    "page_up": ["pageup", "ctrl+b"],
    "back": ["q", "escape"],
    "help": ["f1"],
}
