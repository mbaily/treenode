"""Full-screen pickers (SPEC §9.2, §9.3) and the command palette."""

from dataclasses import dataclass, field
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.widgets import Input

from treenode.core.fuzzy import fuzzy_score
from treenode.core.store import Store
from treenode.ui.base import BaseScreen
from treenode.ui.query_complete import QueryCompletion
from treenode.ui.widgets import RowList

MAX_ROWS = 500


@dataclass(slots=True)
class PickItem:
    value: Any
    name: str                    # substring mode matches this
    path: str = ""               # fuzzy mode matches this; shown as context
    note: str = ""               # dim extra text
    _fold: str = field(default="", repr=False)


def node_items(store: Store, exclude: set[int] | None = None,
               root: int | None = None) -> list[PickItem]:
    """Every live node (under root) as a PickItem, in tree order."""
    idx = store.index
    exclude = exclude or set()
    paths: dict[int | None, str] = {None: ""}
    if root is not None:
        paths[root] = idx.path(root)
    out = []
    for nid in idx.walk(root):
        e = idx.get(nid)
        parent = paths.get(e.parent_id, "")
        p = f"{parent}/{e.name}" if parent else e.name
        paths[nid] = p
        if nid not in exclude:
            out.append(PickItem(nid, e.name, p))
    return out


class PickerScreen(BaseScreen):
    """Dismisses with the chosen item's value, or None."""

    DEFAULT_CSS = """
    PickerScreen #filter { height: 3; }
    """

    def __init__(self, title: str, items: list[PickItem], *, fuzzy: bool = False,
                 allow_fuzzy: bool = True, initial: str = "", placeholder: str = ""):
        super().__init__()
        self.title_text = title
        self.items = items
        self.fuzzy = fuzzy
        self.allow_fuzzy = allow_fuzzy
        self.initial = initial
        self.placeholder = placeholder
        self.shown: list[PickItem] = []

    def compose_body(self) -> ComposeResult:
        yield Input(self.initial, placeholder=self.placeholder or "type to filter", id="filter")
        lst = RowList(id="results", empty_text="(no matches)")
        lst.can_focus = False
        lst.on_row_clicked = self.on_pick_click
        yield lst

    def on_mount(self) -> None:
        super().on_mount()
        self._update_title()
        self.refilter(self.initial)
        self.query_one("#filter", Input).focus()

    def _update_title(self) -> None:
        mode = "fuzzy path" if self.fuzzy else "name contains"
        hint = "  ·  ctrl+f: toggle fuzzy" if self.allow_fuzzy else ""
        self.set_title(f"{self.title_text}   [{mode}]{hint}  ·  enter: choose  ·  esc: cancel")

    @property
    def text_input_active(self) -> bool:
        return True

    def focus_main(self) -> None:
        self.query_one("#filter", Input).focus()

    @property
    def results(self) -> RowList:
        return self.query_one("#results", RowList)

    def filter_items(self, text: str) -> list[PickItem]:
        text = text.strip()
        if not text:
            return self.items[:MAX_ROWS]
        if self.fuzzy:
            scored = []
            for it in self.items:
                s = fuzzy_score(text, it.path or it.name)
                if s is not None:
                    scored.append((s, it))
            scored.sort(key=lambda p: -p[0])
            return [it for _, it in scored[:MAX_ROWS]]
        needle = text.casefold()
        out = []
        for it in self.items:
            if needle in it.name.casefold():
                out.append(it)
                if len(out) >= MAX_ROWS:
                    break
        return out

    def refilter(self, text: str) -> None:
        self.shown = self.filter_items(text)
        rows = []
        for it in self.shown:
            t = Text.assemble((it.name, "bold"))
            if it.path and it.path != it.name:
                t.append("   " + it.path, style="dim")
            if it.note:
                t.append("   " + it.note, style="dim italic")
            rows.append(t)
        self.results.set_rows(rows, cursor=0)
        total = len(self.items)
        more = "+" if len(self.shown) >= MAX_ROWS else ""
        self.flash(f"{len(self.shown)}{more} of {total}")

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "filter":
            event.stop()
            self.refilter(event.value)
        else:
            super().on_input_changed(event)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "filter":
            event.stop()
            self.choose()
        else:
            super().on_input_submitted(event)

    def choose(self) -> None:
        lst = self.results
        if self.shown and 0 <= lst.cursor < len(self.shown):
            self.dismiss(self.shown[lst.cursor].value)

    def on_pick_click(self, index: int) -> None:
        self.choose()

    async def on_key(self, event: events.Key) -> None:
        if self.prompting or self._confirm_future is not None:
            return
        lst = self.results
        handled = True
        match event.key:
            case "down" | "ctrl+n" | "ctrl+j":
                lst.move_by(1)
            case "up" | "ctrl+p" | "ctrl+k":
                lst.move_by(-1)
            case "pagedown":
                lst.move_by(lst.page_height)
            case "pageup":
                lst.move_by(-lst.page_height)
            case "enter":
                self.choose()
            case "escape":
                self.dismiss(None)
            case "ctrl+f" if self.allow_fuzzy:
                self.fuzzy = not self.fuzzy
                self._update_title()
                self.refilter(self.query_one("#filter", Input).value)
            case "tab":
                self.on_tab()
            case _:
                handled = False
        if handled:
            event.stop()
            event.prevent_default()

    def on_tab(self) -> None:
        pass


@dataclass(frozen=True, slots=True)
class CommandSpec:
    name: str
    args: str
    help: str


COMMANDS: list[CommandSpec] = [
    CommandSpec("q", "", "quit"),
    CommandSpec("wq", "", "quit (changes save immediately)"),
    CommandSpec("x", "", "quit (changes save immediately)"),
    CommandSpec("w", "", "confirm saved (changes save immediately)"),
    CommandSpec("new", "TYPE", "add a child node of the given type"),
    CommandSpec("type", "NAME", "change type of selection/cursor"),
    CommandSpec("types", "", "type tree"),
    CommandSpec("tags", "[QUERY]", "tag browser (optionally filtered by node query)"),
    CommandSpec("trash", "", "trash"),
    CommandSpec("bookmarks", "", "bookmarks"),
    CommandSpec("bookmark", "NAME", "bookmark cursor node with a name"),
    CommandSpec("favourite", "[on|off]", "star/unstar cursor node"),
    CommandSpec("favourites", "", "hoist a favourite list (g f)"),
    CommandSpec("pinned", "", "open a pinned search in List or Tree view (g F)"),
    CommandSpec("planner", "[PROFILE]", "batch planner and context rules (g r)"),
    CommandSpec("searches", "", "saved searches"),
    CommandSpec("search", "QUERY | save NAME QUERY", "run a query / save it"),
    CommandSpec("voices", "", "voice readouts (web speech config)"),
    CommandSpec("voice", "[add NAME [WORDS] QUERY | delete NAME]", "configure voice readouts (web speech)"),
    CommandSpec("grep", "TEXT [QUERY]", "full-text search across names, notes & text fields"),
    CommandSpec("filter", "[QUERY]", "live hierarchical tree filter (blank clears)"),
    CommandSpec("unfilter", "", "clear active tree filter"),
    CommandSpec("select", "QUERY", "add query matches to selection"),
    CommandSpec("select!", "QUERY", "replace selection with query matches"),
    CommandSpec("field", "add NAME KIND [VALUE] | delete [NAME]",
                "add/delete a custom field on the selection (or cursor node)"),
    CommandSpec("sheet", "", "open (or add) a spreadsheet on the cursor node"),
    CommandSpec("branch", "[NAME]", "open branches (or create & switch to NAME) on cursor node"),
    CommandSpec("branches", "", "open branches for cursor node"),
    CommandSpec("snapshot", "[LABEL]", "take a snapshot of the cursor node & subtree"),
    CommandSpec("snapshots", "", "open snapshots for cursor node"),
    CommandSpec("dbsnapshot", "[LABEL]", "take a whole-database snapshot"),
    CommandSpec("dbsnapshots", "", "open whole-database snapshots"),
    CommandSpec("sort", "name|type|created|modified|FIELD [desc]", "sort children of cursor node"),
    CommandSpec("clone", "shallow", "clone cursor/selection without children (as siblings)"),
    CommandSpec("fill", "", "fill series: add sibling below continuing the name pattern (also +)"),
    CommandSpec("yank", "path|name", "copy path or name of cursor node"),
    CommandSpec("hoist", "", "hoist cursor node"),
    CommandSpec("unhoist", "", "remove all hoisting"),
    CommandSpec("undo", "clear", "clear undo history"),
    CommandSpec("undolist", "", "undo history"),
    CommandSpec("log", "[here]", "event log (all sessions; 'here' for cursor node)"),
    CommandSpec("sync", "[full | auto [on|off] | status]", "sync replica with remote server (also g y)"),
    CommandSpec("conflicts", "", "inspect or dismiss superseded sync conflicts"),
    CommandSpec("import", "[FMT] PATH [--child|--below|--above|--top] [--merge] [--merge-key FIELD]",
                "import file (json|jsonl|opml|md|csv|txt)"),
    CommandSpec("export", "[FMT] PATH [--subtree]", "export whole tree or cursor/selection subtrees"),
    CommandSpec("check", "[--repair]", "integrity check"),
    CommandSpec("backup", "", "back up the database file now"),
    CommandSpec("expand", "", "open all folds under cursor"),
    CommandSpec("collapse", "", "close all folds under cursor"),
    CommandSpec("help", "", "key help"),
]
COMMAND_NAMES = {c.name for c in COMMANDS}


class CommandPalette(PickerScreen):
    """`:` — filter commands; Enter runs the typed command line (or the
    highlighted command when navigated to or when the first word is not a
    command); Tab completes."""

    def __init__(self, initial: str = ""):
        items = [PickItem(c.name, c.name, note=f"{c.args}  — {c.help}" if c.args else f"— {c.help}")
                 for c in COMMANDS]
        super().__init__("Command", items, allow_fuzzy=False, initial=initial,
                         placeholder="command [args]")
        self._navigated = False
        self.completion = QueryCompletion()

    def refilter(self, text: str) -> None:
        self._navigated = False
        super().refilter(text)

    async def on_key(self, event: events.Key) -> None:
        if event.key in ("tab", "shift+tab"):
            inp = self.query_one("#filter", Input)
            cmd, sep, _ = inp.value[:inp.cursor_position].lstrip().partition(" ")
            if sep and not self._navigated and cmd in {"filter", "search", "select", "select!", "tags", "grep"}:
                event.stop()
                event.prevent_default()
                if not self.completion.cycle(self.store, inp, event.key == "shift+tab"):
                    self.flash("no query completions")
                return
        nav = event.key in ("down", "ctrl+n", "ctrl+j", "up", "ctrl+p", "ctrl+k", "pagedown", "pageup")
        before = self.results.cursor if nav else -1
        await super().on_key(event)
        if nav and self.results.cursor != before:
            self._navigated = True

    def filter_items(self, text: str) -> list[PickItem]:
        word = text.strip().split(" ", 1)[0].casefold()
        if not word:
            return list(self.items)
        starts = [i for i in self.items if i.name.startswith(word)]
        contains = [i for i in self.items if word in i.name and i not in starts]
        return starts + contains

    def choose(self) -> None:
        text = self.query_one("#filter", Input).value.strip()
        lst = self.results
        if self._navigated and self.shown and 0 <= lst.cursor < len(self.shown):
            rest = text.split(" ", 1)[1] if " " in text else ""
            self.dismiss((self.shown[lst.cursor].value + " " + rest).strip())
            return
        if not text:
            self.dismiss(None)  # like vim: ':' then Enter does nothing
            return
        first = text.split(" ", 1)[0]
        if first in COMMAND_NAMES:
            self.dismiss(text)
            return
        if self.shown and 0 <= lst.cursor < len(self.shown):
            rest = text.split(" ", 1)[1] if " " in text else ""
            self.dismiss((self.shown[lst.cursor].value + " " + rest).strip())
        elif text:
            self.dismiss(text)

    def on_pick_click(self, index: int) -> None:
        if self.shown and 0 <= index < len(self.shown):
            text = self.query_one("#filter", Input).value.strip()
            rest = text.split(" ", 1)[1] if " " in text else ""
            self.dismiss((self.shown[index].value + " " + rest).strip())

    def on_tab(self) -> None:
        lst = self.results
        if self.shown and 0 <= lst.cursor < len(self.shown):
            inp = self.query_one("#filter", Input)
            rest = inp.value.split(" ", 1)[1] if " " in inp.value else ""
            inp.value = self.shown[lst.cursor].value + " " + rest
            inp.cursor_position = len(inp.value)
