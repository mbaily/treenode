"""List screens: help, trash, tags, bookmarks, saved searches, search
results, undo history, check results."""

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.app import ComposeResult

from treenode.core import ops
from treenode.core.check import Issue
from treenode.core.query import (
    QUERY_HELP_LINES,
    QueryError,
    SearchTerm,
    combine_tag_query,
    extract_search_terms,
    find_highlight_spans,
    group_results,
    match_snippet,
    parse_query,
    run_query,
    strip_query_prefix,
)
from treenode.core.tagops import all_tags, rename_tag
from treenode.core.tags import normalize_tag
from treenode.errors import TreenodeError, ValidationError
from treenode.ui.base import BaseScreen
from treenode.ui.keymap import LIST_KEYS, TREE_DESCRIPTIONS, Keymap
from treenode.ui.widgets import RowList


def _when(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ts


class ListScreen(BaseScreen):
    """A titled RowList over `self.items`; subclasses implement load()."""

    HELP = ""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[Any] = []

    def compose_body(self) -> ComposeResult:
        yield RowList(id="list", empty_text=self.empty_text())

    def empty_text(self) -> str:
        return "(nothing here)"

    @property
    def lst(self) -> RowList:
        return self.query_one("#list", RowList)

    def on_mount(self) -> None:
        super().on_mount()
        self.set_title(f"{self.TITLE_TEXT}   {self.HELP}".rstrip())
        self.reload()
        self.lst.focus()

    def on_screen_resume(self) -> None:
        self.reload()

    def load(self) -> list[tuple[Any, Text]]:
        return []

    def reload(self, cursor: int | None = None) -> None:
        pairs = self.load()
        self.items = [p[0] for p in pairs]
        self.lst.set_rows([p[1] for p in pairs], cursor)

    @property
    def current(self) -> Any:
        i = self.lst.cursor
        return self.items[i] if 0 <= i < len(self.items) else None

    def do_undo(self) -> None:
        label = self.store.undo()
        self.flash(f"undid: {label}" if label else "nothing to undo")
        self.reload()

    def do_redo(self) -> None:
        label = self.store.redo()
        self.flash(f"redid: {label}" if label else "nothing to redo")
        self.reload()


UNDO_KEYS = {"undo": ["u"], "redo": ["ctrl+r"]}


class HelpScreen(ListScreen):
    KEYMAP = LIST_KEYS | {
        "search_help": ["/"],
        "search_next": ["n"],
        "search_prev": ["N"],
        "write_help": ["w"],
    }
    SCREEN_NAME = "help"
    TITLE_TEXT = "Help"
    HELP = "(/: search · n/N: next/previous match · w: write to file · q: back)"

    def __init__(self, for_screen: BaseScreen | None = None):
        super().__init__()
        self.for_screen = for_screen
        self.search_text = ""

    def _show_match(self, text: str, start: int, *, step: int = 1,
                    skip_current: bool = False) -> None:
        count = self.lst.row_count()
        if not count:
            return
        needle = text.casefold()
        first = 1 if skip_current else 0
        for offset in range(first, first + count):
            row = (start + offset * step) % count
            if needle in self.lst.get_row(row).plain.casefold():
                self.lst.move_cursor(row)
                self.status.set("")
                return
        self.lst.move_cursor(start)
        self.flash(f"no match: {text}", error=True)

    async def do_search_help(self) -> None:
        start = self.lst.cursor

        def preview(text: str) -> None:
            if text:
                self._show_match(text, start)
            else:
                self.lst.move_cursor(start)
                self.status.set("")

        text = await self.ask("/", on_change=preview)
        if text:
            self.search_text = text
        preview(text or "")

    def _repeat_search(self, step: int) -> None:
        if not self.search_text:
            self.flash("no previous search", error=True)
            return
        self._show_match(self.search_text, self.lst.cursor, step=step, skip_current=True)

    def do_search_next(self) -> None:
        self._repeat_search(1)

    def do_search_prev(self) -> None:
        self._repeat_search(-1)

    def plain_text(self) -> str:
        lines = [self.lst.get_row(i).plain.rstrip() for i in range(self.lst.row_count())]
        return "\n".join(lines) + "\n"

    async def do_write_help(self) -> None:
        raw = await self.ask("Write help to file:")
        if raw is None or not raw.strip():
            return
        path = Path(raw.strip()).expanduser()
        if path.is_file() and not await self.confirm(f"Overwrite {path}?"):
            return
        try:
            path.write_text(self.plain_text(), encoding="utf-8")
        except OSError as e:
            raise ValidationError(str(e)) from e
        self.flash(f"wrote help to {path}")

    def load(self) -> list[tuple[Any, Text]]:
        out: list[tuple[Any, Text]] = []
        scr = self.for_screen
        km: Keymap = scr.keymap if scr is not None else self.keymap
        out.append((None, Text(f"Keys for this screen ({scr.SCREEN_NAME if scr else 'list'})",
                               style="bold underline")))
        for action, seqs in km.bindings.items():
            desc = TREE_DESCRIPTIONS.get(action, action.replace("_", " "))
            t = Text.assemble((f"  {', '.join(seqs):<22}", "bold cyan"))
            t.append(desc)
            out.append((action, t))
        if scr is not None and scr.SCREEN_NAME == "tree":
            from treenode.ui.screens.picker import COMMANDS
            out.append((None, Text("")))
            out.append((None, Text("Commands (press : )", style="bold underline")))
            for c in COMMANDS:
                t = Text.assemble((f"  :{c.name} {c.args}".ljust(46), "bold cyan"))
                t.append(c.help)
                out.append((c.name, t))
        if scr is not None and scr.SCREEN_NAME in ("tree", "tags", "searches", "results", "voice", "planner_setup"):
            out.append((None, Text("")))
            out.append((None, Text("Query syntax (:search, :select, :tags, Tags filter)", style="bold underline")))
            out.append((None, Text("  Tab / Shift+Tab    Cycle query completions at the cursor", "cyan")))
            for syntax, desc in QUERY_HELP_LINES:
                t = Text.assemble((f"  {syntax:<56}", "bold cyan"))
                t.append(desc)
                out.append((syntax, t))
        cfg = self.tapp.config.path
        out.append((None, Text("")))
        out.append((None, Text(f"Rebind keys in {cfg} under \"keybindings\", e.g. "
                               '{"tree.delete": ["d d", "delete"]}', style="dim")))
        return out


# ---- trash ---------------------------------------------------------------------------

class TrashScreen(ListScreen):
    KEYMAP = LIST_KEYS | UNDO_KEYS | {"restore": ["r", "enter"], "restore_batch": ["R"],
                                      "purge": ["x", "d d"], "empty": ["X"]}
    SCREEN_NAME = "trash"
    TITLE_TEXT = "Trash"
    HELP = "(r: restore · R: restore whole batch · x: purge · X: empty trash · q: back)"

    def empty_text(self) -> str:
        return "(trash is empty)"

    def load(self) -> list[tuple[Any, Text]]:
        out = []
        idx = self.store.index
        for r in ops.trash_items(self.store):
            n = len(idx.descendants(r["id"]))
            t = Text.assemble((f"[{r['deleted_batch']}] ", "dim"))
            t.append(r["name"], style="bold")
            if n:
                t.append(f"  (+{n} below)", style="dim")
            parent = r["orig_parent_id"]
            where = idx.path(parent) if parent is not None and idx.is_live(parent) else "(top level)"
            t.append(f"   from {where}   deleted {_when(r['deleted_at'])}", style="dim italic")
            out.append((r, t))
        return out

    def do_restore(self) -> None:
        r = self.current
        if r is None:
            return
        fb = ops.restore_nodes(self.store, [r["id"]])
        self.flash("restored" + (" to top level (original parent gone)" if fb else ""))
        self.reload()

    def do_restore_batch(self) -> None:
        r = self.current
        if r is None:
            return
        fb = ops.restore_batch(self.store, r["deleted_batch"])
        self.flash(f"restored batch {r['deleted_batch']}" + (f"; {len(fb)} to top level" if fb else ""))
        self.reload()

    async def do_purge(self) -> None:
        r = self.current
        if r is None:
            return
        if await self.confirm(f"Permanently delete {r['name']!r} and everything below it?"):
            ops.purge_nodes(self.store, [r["id"]])
            self.reload()

    async def do_empty(self) -> None:
        if not self.items:
            return
        if await self.confirm(f"Permanently delete all {len(self.items)} trashed item(s)?"):
            n = ops.empty_trash(self.store)
            self.flash(f"purged {n} item(s) (u to undo)")
            self.reload()


# ---- tags ------------------------------------------------------------------------------

class TagBrowserScreen(ListScreen):
    KEYMAP = LIST_KEYS | UNDO_KEYS | {
        "open": ["enter"],
        "rename": ["r"],
        "filter": ["/"],
        "query_filter": ["f"],
        "saved_filter": ["F"],
        "save_filter": ["S"],
        "clear_query": ["c"],
        "select": ["s"],
    }
    SCREEN_NAME = "tags"
    TITLE_TEXT = "Tags"
    HELP = "(enter: show · s: select · f: query filter · F: saved search · S: save filter · /: names · r: rename · q: back)"

    def __init__(self, node_query: str = "") -> None:
        super().__init__()
        self.filter = ""
        self.node_query = strip_query_prefix(node_query)
        self.matched_count: int | None = None

    def empty_text(self) -> str:
        if self.node_query:
            return f"(no tags on nodes matching: {self.node_query})"
        return "(no tags)"

    def _update_header(self) -> None:
        if self.node_query:
            n = self.matched_count if self.matched_count is not None else 0
            self.set_title(
                f"Tags [filter: {self.node_query} — {n} node(s)]   "
                "(enter: show · s: select · f: edit · F: saved · S: save · c: clear · /: names · q: back)"
            )
        else:
            self.set_title(f"{self.TITLE_TEXT}   {self.HELP}".rstrip())

    def load(self) -> list[tuple[Any, Text]]:
        out = []
        if self.node_query:
            try:
                ids = run_query(self.store, self.node_query)
            except QueryError as e:
                self.matched_count = 0
                self._update_header()
                self.flash(str(e), error=True)
                return []
            self.matched_count = len(ids)
            counts = all_tags(self.store, node_ids=ids)
        else:
            self.matched_count = None
            counts = all_tags(self.store)
        self._update_header()
        self.lst.empty_text = self.empty_text()
        f = self.filter.casefold().lstrip("#")
        for tag, count in counts.items():
            if f and f not in tag:
                continue
            depth = tag.count("/")
            leaf = tag.rsplit("/", 1)[-1]
            t = Text.assemble(("  " * depth + "#" + (leaf if depth else tag), "bold"))
            t.append(f"  {count}", style="dim")
            if depth:
                t.append(f"   #{tag}", style="dim italic")
            out.append((tag, t))
        return out

    async def do_filter(self) -> None:
        def on_change(v: str) -> None:
            self.filter = v
            self.reload(0)
        v = await self.ask("filter tags:", self.filter, on_change=on_change)
        if v is None:
            self.filter = ""
            self.reload()

    async def do_query_filter(self) -> None:
        v = await self.ask("Node query filter (blank to clear):", self.node_query, query=True)
        if v is None:
            return
        q = strip_query_prefix(v)
        if q:
            run_query(self.store, q)  # validate before replacing current filter
        self.node_query = q
        self.reload(0)
        if q:
            self.flash(f"filtered tags to {self.matched_count} matching node(s)")
        else:
            self.flash("cleared node query filter")

    async def do_saved_filter(self) -> None:
        from treenode.ui.screens.picker import PickerScreen, PickItem
        saved = self.store.read("SELECT * FROM saved_search ORDER BY position, id")
        items: list[PickItem] = []
        if self.node_query:
            items.append(PickItem("", "(clear filter)", note="show tags from all live nodes"))
        for s in saved:
            items.append(PickItem(s["query"], s["name"], note=s["query"]))
        if not items:
            self.flash("no saved searches — save one with :search save NAME QUERY")
            return
        picked = await self.app.push_screen_wait(
            PickerScreen("Filter tags by saved search", items, allow_fuzzy=False)
        )
        if picked is None:
            return
        q = str(picked).strip()
        if q:
            run_query(self.store, q)
        self.node_query = q
        self.reload(0)
        if q:
            self.flash(f"filtered tags to {self.matched_count} matching node(s)")
        else:
            self.flash("cleared node query filter")

    async def do_save_filter(self) -> None:
        if not self.node_query:
            self.flash("no node query filter active (press f to set one)")
            return
        name = await self.ask("Save filter query as:")
        if name:
            ops.save_search(self.store, name, "?" + self.node_query)
            self.flash(f"saved search {name!r}")

    def do_clear_query(self) -> None:
        if not self.node_query:
            return
        self.node_query = ""
        self.reload(0)
        self.flash("cleared node query filter")

    def _composed_query(self, tag: str) -> str:
        return combine_tag_query(tag, self.node_query)

    def do_open(self) -> None:
        tag = self.current
        if tag:
            q = self._composed_query(tag)
            self.app.push_screen(SearchResultsScreen(q, run_query(self.store, q)))

    def do_select(self) -> None:
        tag = self.current
        if tag:
            q = self._composed_query(tag)
            ids = run_query(self.store, q)
            self.tapp.selection.update(ids)
            self.flash(f"selected {len(ids)} node(s) matching {q}")
            self.update_info()

    async def do_rename(self) -> None:
        tag = self.current
        if not tag:
            return
        new = await self.ask(f"Rename #{tag} to:", "#" + tag)
        if not new or not new.strip():
            return
        target = normalize_tag(new)
        if target == tag:
            return
        merge = target in all_tags(self.store)
        if merge and not await self.confirm(f"#{target} exists — merge #{tag} into it?"):
            return
        n = rename_tag(self.store, tag, target)
        self.flash(f"{'merged' if merge else 'renamed'} #{tag} → #{target} on {n} node(s)")
        self.reload()


# ---- bookmarks --------------------------------------------------------------------------

class BookmarksScreen(ListScreen):
    KEYMAP = LIST_KEYS | UNDO_KEYS | {"open": ["enter"], "rename": ["r"], "delete": ["d d", "x"],
                                      "move_down": ["J"], "move_up": ["K"]}
    SCREEN_NAME = "bookmarks"
    TITLE_TEXT = "Bookmarks"
    HELP = "(enter: jump · r: rename · dd: delete · J/K: reorder · q: back)"

    def empty_text(self) -> str:
        return "(no bookmarks — m<letter> or :bookmark NAME in the tree)"

    def load(self) -> list[tuple[Any, Text]]:
        out = []
        idx = self.store.index
        for b in self.store.read("SELECT * FROM bookmark ORDER BY position, id"):
            t = Text.assemble((f"'{b['letter']} " if b["letter"] else "   ", "bold cyan"))
            t.append(b["name"], style="bold")
            nid = b["node_id"]
            if idx.is_live(nid):
                where = idx.path(nid)
            elif nid in idx and idx.is_in_inactive_branch(nid):
                from treenode.core import versioning as _V
                bname = _V.inactive_branch_label(self.store, nid) or "inactive"
                where = f"(in branch '{bname}')"
            else:
                where = "(in trash)"
            t.append(f"   {where}", style="dim")
            out.append((b, t))
        return out

    def do_open(self) -> None:
        b = self.current
        if b:
            self.tapp.goto_node(b["node_id"])

    async def do_rename(self) -> None:
        b = self.current
        if b:
            v = await self.ask("Bookmark name:", b["name"])
            if v:
                ops.rename_bookmark(self.store, b["id"], v)
                self.reload()

    def do_delete(self) -> None:
        b = self.current
        if b:
            ops.delete_bookmark(self.store, b["id"])
            self.reload()

    def _shift(self, d: int) -> None:
        b = self.current
        if b and ops.shift_bookmark(self.store, b["id"], d):
            self.reload(self.lst.cursor + d)

    def do_move_down(self) -> None:
        self._shift(1)

    def do_move_up(self) -> None:
        self._shift(-1)


# ---- saved searches -----------------------------------------------------------------------

class SavedSearchesScreen(ListScreen):
    KEYMAP = LIST_KEYS | UNDO_KEYS | {"open": ["enter"], "filter_tree": ["f"], "add": ["a", "o"], "edit": ["e", "i"],
                                      "rename": ["r"], "delete": ["d d", "x"], "select": ["s"],
                                      "pin": ["p"], "view_mode": ["v"], "open_tags": ["t"], "move_down": ["J"], "move_up": ["K"]}
    SCREEN_NAME = "searches"
    TITLE_TEXT = "Saved searches"
    HELP = "(enter: list · f: tree · p: pin · v: shortcut view · s: select · t: tags · a: add · e: edit · r: rename · J/K: reorder · dd: delete · q: back)"

    def empty_text(self) -> str:
        return "(no saved searches — press a to add one)"

    def load(self) -> list[tuple[Any, Text]]:
        out = []
        for s in self.store.read("SELECT * FROM saved_search ORDER BY position, id"):
            t = Text.assemble(("★ " if s["pinned"] else "  ", "bold yellow"), (s["name"], "bold"))
            t.append(f"  [{s.get('view_mode', 'list')}] ", style="dim")
            t.append(s["query"], style="cyan")
            out.append((s, t))
        return out

    def do_pin(self) -> None:
        if s := self.current:
            ops.set_search_pinned(self.store, s["id"], not s["pinned"])
            self.reload()
            self.flash("unpinned" if s["pinned"] else "pinned (g F from tree)")

    def do_view_mode(self) -> None:
        if s := self.current:
            mode = "list" if s.get("view_mode") == "tree" else "tree"
            ops.set_search_view_mode(self.store, s["id"], mode)
            self.reload()
            self.flash(f"shortcut opens in {mode} view")

    def do_open(self) -> None:
        s = self.current
        if s:
            self.app.push_screen(SearchResultsScreen(s["query"], run_query(self.store, s["query"]),
                                                     title=s["name"]))

    def do_filter_tree(self) -> None:
        s = self.current
        if s:
            q = s["query"]
            run_query(self.store, q)
            self.tapp.tree_screen.apply_tree_filter(q)
            self.tapp.pop_to_tree()

    def do_select(self) -> None:
        s = self.current
        if s:
            ids = run_query(self.store, s["query"])
            self.tapp.selection.update(ids)
            self.flash(f"selected {len(ids)} node(s)")
            self.update_info()

    async def do_add(self) -> None:
        name = await self.ask("Search name:")
        if not name:
            return
        q = await self.ask("Query:", query=True)
        if not q:
            return
        clean = strip_query_prefix(q)
        if not clean:
            return
        run_query(self.store, clean)
        ops.save_search(self.store, name, q)
        self.reload()

    async def do_edit(self) -> None:
        s = self.current
        if s:
            initial = s["query"]
            q = await self.ask("Query:", "?" + initial if initial.startswith("?") else initial, query=True)
            if q:
                clean = strip_query_prefix(q)
                if not clean:
                    return
                run_query(self.store, clean)
                sid = self.store.resolve_entity_id("saved_search", s["id"])
                ops.update_search_query(self.store, sid, q)
                self.reload()

    async def do_rename(self) -> None:
        s = self.current
        if s:
            v = await self.ask("Name:", s["name"])
            if v and v != s["name"]:
                ops.rename_search(self.store, self.store.resolve_entity_id("saved_search", s["id"]), v)
                self.reload()

    def do_delete(self) -> None:
        s = self.current
        if s:
            ops.delete_search(self.store, s["id"])
            self.reload()

    def _shift(self, d: int) -> None:
        s = self.current
        if s and ops.shift_search(self.store, s["id"], d):
            self.reload(self.lst.cursor + d)

    def do_move_down(self) -> None:
        self._shift(1)

    def do_move_up(self) -> None:
        self._shift(-1)

    def do_open_tags(self) -> None:
        s = self.current
        if s:
            self.app.push_screen(TagBrowserScreen(node_query=s["query"]))


# ---- voice readouts (config only; speech runs in the web client) ---------------------------

def _parse_nonneg_int(raw: str) -> int:
    s = raw.strip()
    if not s or not s.isdigit():
        raise ValidationError("enter a non-negative integer (0 = all words)")
    return int(s)


class VoicePreviewScreen(ListScreen):
    KEYMAP = LIST_KEYS | {"open": ["enter"]}
    SCREEN_NAME = "voice_preview"

    def __init__(self, readout_id: int):
        super().__init__()
        self.readout_id = readout_id

    def load(self):
        from treenode.core.voice import evaluate_voice_readout, format_voice_text

        self.readout_id = self.store.resolve_entity_id("voice_readout", self.readout_id)
        readout = self.store.get("voice_readout", self.readout_id)
        if readout is None:
            self.set_title("Readout removed · q back")
            return []
        self.set_title(f"Spoken text · {readout['name']} · enter jump · q back")
        try:
            result = evaluate_voice_readout(self.store, readout)
        except QueryError as exc:
            return [(None, Text(str(exc), "red"))]
        phrases = [(item.id, format_voice_text(result.name, [item.spoken])) for item in result.items]
        width = max(10, self.size.width - 5)
        return [(nid, line) for nid, phrase in phrases or [(None, result.text)]
                for line in Text(phrase).wrap(self.app.console, width)]

    def on_resize(self):
        if self.is_mounted and self.items:
            self.reload()

    def do_open(self):
        if self.current is not None:
            self.tapp.goto_node(self.current)


class VoiceReadoutsScreen(ListScreen):
    KEYMAP = LIST_KEYS | UNDO_KEYS | {
        "open": ["enter"], "matches": ["f"],
        "add": ["a", "o"],
        "edit": ["e", "i"],
        "words": ["w"],
        "toggle_tags": ["t"],
        "pin": ["p"],
        "rename": ["r"],
        "delete": ["d d", "x"],
        "move_down": ["J"],
        "move_up": ["K"],
    }
    SCREEN_NAME = "voice"
    TITLE_TEXT = "Voice readouts"
    HELP = "(enter: spoken text · f: matches · a: add · e: edit · w: words · t: #tags · p: favourite · r: rename · J/K: reorder · dd: delete · q: back)"

    def empty_text(self) -> str:
        return "(no voice readouts — press a to add one)"

    def load(self) -> list[tuple[Any, Text]]:
        out = []
        for v in self.store.read("SELECT * FROM voice_readout ORDER BY position, id"):
            mw = int(v["max_words"])
            wlabel = "all words" if mw <= 0 else ("1 word" if mw == 1 else f"{mw} words")
            t = Text()
            if v.get("pinned"):
                t.append("★ ", style="bold yellow")
            t.append(v["name"], style="bold")
            t.append(f"  [{wlabel}]", style="yellow")
            if v.get("skip_tags"):
                t.append(" [skip #tags]", style="dim")
            t.append(f"   {v['query']}", style="cyan")
            out.append((v, t))
        return out

    def do_open(self) -> None:
        if v := self.current:
            self.app.push_screen(VoicePreviewScreen(v["id"]))

    def do_matches(self) -> None:
        v = self.current
        if v:
            self.app.push_screen(
                SearchResultsScreen(
                    v["query"],
                    run_query(self.store, v["query"]),
                    title=f"Voice: {v['name']}",
                )
            )

    async def do_add(self) -> None:
        name = await self.ask("Voice readout name:")
        if not name or not name.strip():
            return
        q = await self.ask("Filter query:", query=True)
        if not q or not q.strip():
            return
        raw_mw = await self.ask("First N words per item (0 = all):", "10")
        if raw_mw is None:
            return
        mw = _parse_nonneg_int(raw_mw)
        ops.save_voice_readout(self.store, name, q, mw)
        self.flash(f"saved voice readout {name.strip()!r}")
        self.reload()

    async def do_edit(self) -> None:
        v = self.current
        if not v:
            return
        q = await self.ask("Filter query:", v["query"], query=True)
        if q is None or not q.strip():
            return
        ops.update_voice_readout(self.store, self.store.resolve_entity_id("voice_readout", v["id"]), query=q)
        self.reload()

    async def do_words(self) -> None:
        v = self.current
        if not v:
            return
        raw_mw = await self.ask("First N words per item (0 = all):", str(v["max_words"]))
        if raw_mw is None:
            return
        mw = _parse_nonneg_int(raw_mw)
        ops.update_voice_readout(self.store, self.store.resolve_entity_id("voice_readout", v["id"]), max_words=mw)
        self.reload()

    def do_toggle_tags(self) -> None:
        v = self.current
        if not v:
            return
        new_skip = not bool(v.get("skip_tags"))
        ops.update_voice_readout(self.store, v["id"], skip_tags=new_skip)
        self.flash("skipping #tags" if new_skip else "speaking cleaned #tags")
        self.reload()

    def do_pin(self) -> None:
        v = self.current
        if not v:
            return
        new_pin = not bool(v.get("pinned"))
        ops.set_voice_readout_pinned(self.store, v["id"], new_pin)
        self.flash(f"{'favourited' if new_pin else 'unfavourited'} {v['name']!r}")
        self.reload()

    async def do_rename(self) -> None:
        v = self.current
        if not v:
            return
        new_name = await self.ask("Name:", v["name"])
        if new_name and new_name.strip() != v["name"]:
            ops.update_voice_readout(self.store, self.store.resolve_entity_id("voice_readout", v["id"]), name=new_name)
            self.reload()

    def do_delete(self) -> None:
        v = self.current
        if v:
            ops.delete_voice_readout(self.store, v["id"])
            self.reload()

    def _shift(self, d: int) -> None:
        v = self.current
        if v and ops.shift_voice_readout(self.store, v["id"], d):
            self.reload(self.lst.cursor + d)

    def do_move_down(self) -> None:
        self._shift(1)

    def do_move_up(self) -> None:
        self._shift(-1)


# ---- search results -------------------------------------------------------------------------

def _highlighted_text(text: str, spans: list[tuple[int, int]] | tuple[tuple[int, int], ...],
                      base_style: str = "", hit_style: str = "bold black on yellow") -> Text:
    t = Text()
    pos = 0
    for s, e in spans:
        if s > pos:
            t.append(text[pos:s], style=base_style)
        if e > s:
            t.append(text[s:e], style=hit_style)
        pos = e
    if pos < len(text):
        t.append(text[pos:], style=base_style)
    return t


class SearchResultsScreen(ListScreen):
    KEYMAP = LIST_KEYS | {"open": ["enter"], "select_all": ["a"], "toggle_select": ["space"],
                          "save": ["S"], "details": ["e"], "view_notes": ["v"],
                          "refine_query": ["f"], "filter_tree": ["F"], "open_tags": ["T"]}
    SCREEN_NAME = "results"
    HELP = "(enter: jump · v: notes · space: select · a: select all · e: details · f: edit · F: filter tree · T: tags · S: save · q: back)"

    def __init__(self, query: str, ids: list[int], title: str | None = None, *,
                 root: int | None = None, fixed: bool = False):
        super().__init__()
        self.query_root = root
        self.fixed = fixed
        self._results_version: int | None = None
        self.query_text = query
        self.ids = ids
        self._base_title = title
        self._search_terms: list[SearchTerm] = []
        self.TITLE_TEXT = f"{title or 'Results'}: {query}  — {len(ids)} match(es)"

    def empty_text(self) -> str:
        return "(no matches)"

    def load(self) -> list[tuple[Any, Text]]:
        if self.query_root is not None:
            self.query_root, = self.store.resolve_node_ids([self.query_root])
        if self.fixed:
            self.ids = self.store.resolve_node_ids(self.ids)
        elif self._results_version is not None and self._results_version != self.store.version:
            try:
                self.ids = run_query(self.store, self.query_text, root=self.query_root)
            except QueryError as e:
                self.ids = []
                self.flash(str(e), error=True)
            self.TITLE_TEXT = f"{self._base_title or 'Results'}: {self.query_text}  — {len(self.ids)} match(es)"
            self.set_title(f"{self.TITLE_TEXT}   {self.HELP}")
        self._results_version = self.store.version
        try:
            parsed = parse_query(strip_query_prefix(self.query_text))
        except QueryError:
            parsed = None
        self._search_terms = extract_search_terms(parsed) if parsed is not None else []
        if parsed is None or parsed.group is None:
            return self._rows(self.ids)
        # group:KEY — a header row (no node) above each group's results
        try:
            groups = group_results(self.store, parsed, self.ids)
        except QueryError as e:
            self.flash(str(e))
            return self._rows(self.ids)
        out: list[tuple[Any, Text]] = []
        for g in groups:
            out.append((None, Text.assemble((g.label, "bold yellow"), (f"  {len(g.ids)}", "dim"))))
            out += self._rows(list(g.ids), indent="  ")
        return out

    def _rows(self, ids: list[int], indent: str = "") -> list[tuple[Any, Text]]:
        idx = self.store.index
        sel = self.tapp.selection
        terms = self._search_terms
        name_needles = [tm.needle for tm in terms if tm.scope == "any"]
        out = []
        for nid in ids:
            if nid not in idx:
                continue
            t = Text.assemble((indent + ("● " if nid in sel else "  "), "bold magenta"))
            nname = idx.get(nid).name
            if name_needles:
                spans = find_highlight_spans(nname, name_needles)
                t.append_text(_highlighted_text(nname, spans, base_style="bold"))
            else:
                t.append(nname, style="bold")
            if idx.is_live(nid):
                parent = idx.get(nid).parent_id
                t.append(f"   {idx.path(parent) if parent is not None else '(top level)'}", style="dim")
            elif idx.is_in_inactive_branch(nid):
                from treenode.core import versioning as _V
                bname = _V.inactive_branch_label(self.store, nid) or "inactive"
                t.append(f"   (in branch '{bname}')", style="dim italic")
            else:
                t.append("   (in trash)", style="dim italic")
            out.append((nid, t))
            if terms:
                snip = match_snippet(self.store, nid, terms, max_len=110)
                if snip is not None:
                    st = Text(indent + "    ", style="dim")
                    if snip.source != "notes":
                        st.append(f"{snip.source}: ", style="cyan dim")
                    st.append_text(_highlighted_text(snip.text, snip.spans, base_style="dim"))
                    out.append((nid, st))
        return out

    def do_open(self) -> None:
        nid = self.current
        if nid is not None:
            self.tapp.goto_node(nid)

    def do_details(self) -> None:
        nid = self.current
        if nid is not None and self.store.index.is_live(nid):
            from treenode.ui.screens.details import DetailsScreen
            self.app.push_screen(DetailsScreen(nid))

    def do_view_notes(self) -> None:
        nid = self.current
        if nid is not None and self.store.index.is_live(nid):
            from treenode.ui.screens.markdown import MarkdownScreen
            initial = next((t.needle for t in self._search_terms if t.scope in ("any", "notes")), None)
            self.app.push_screen(MarkdownScreen(nid, initial_search=initial))

    def do_select_all(self) -> None:
        live = [i for i in self.ids if self.store.index.is_live(i)]
        self.tapp.selection.update(live)
        self.flash(f"selected {len(live)} node(s)")
        self.reload()
        self.update_info()

    def do_toggle_select(self) -> None:
        nid = self.current
        if nid is not None and self.store.index.is_live(nid):
            self.tapp.selection.symmetric_difference_update({nid})
            self.reload()
            self.lst.move_by(1)
            self.update_info()

    async def do_save(self) -> None:
        name = await self.ask("Save search as:")
        if name:
            ops.save_search(self.store, name, "?" + self.query_text)
            self.flash(f"saved {name!r}")

    async def do_refine_query(self) -> None:
        v = await self.ask("Query:", self.query_text, query=True)
        if v is None:
            return
        q = strip_query_prefix(v)
        if not q:
            return
        ids = run_query(self.store, q, root=self.query_root)
        self.fixed = False
        self.query_text = q
        self.ids = ids
        self.TITLE_TEXT = f"{self._base_title or 'Results'}: {q}  — {len(ids)} match(es)"
        self.set_title(f"{self.TITLE_TEXT}   {self.HELP}".rstrip())
        self.reload(0)
        self.flash(f"{len(ids)} match(es)")

    def do_open_tags(self) -> None:
        self.app.push_screen(TagBrowserScreen(node_query=self.query_text))

    def do_filter_tree(self) -> None:
        q = strip_query_prefix(self.query_text)
        if not q:
            return
        run_query(self.store, q)
        self.tapp.tree_screen.apply_tree_filter(q)
        self.tapp.pop_to_tree()


# ---- undo history ------------------------------------------------------------------------------

class UndoHistoryScreen(ListScreen):
    KEYMAP = LIST_KEYS | UNDO_KEYS | {"jump": ["enter"], "clear": ["C"]}
    SCREEN_NAME = "undo"
    TITLE_TEXT = "Undo history"
    HELP = "(enter: undo/redo to just after this action · u/ctrl+r · C: clear · q: back)"

    def empty_text(self) -> str:
        return "(no history)"

    def load(self) -> list[tuple[Any, Text]]:
        out = []
        for g in reversed(self.store.undo_history()):
            t = Text.assemble(("  undone  " if g["undone"] else "          ", "dim italic"))
            t.append(f"{_when(g['created_at'])}  ", style="dim")
            t.append(g["label"], style="dim" if g["undone"] else "bold")
            out.append((g, t))
        return out

    def do_jump(self) -> None:
        g = self.current
        if g is None:
            return
        try:
            steps = self.store.undo_to(g["id"])
        finally:
            self.reload(self.lst.cursor)
        self.flash(f"{steps} step(s)")
        self.reload(self.lst.cursor)

    async def do_clear(self) -> None:
        if await self.confirm("Clear all undo history?"):
            self.store.clear_undo()
            self.reload()


# ---- event log ------------------------------------------------------------------------------

def _short_source(src: str) -> str:
    if src == "web" or src.startswith("web:"):
        return "web"
    return src


class EventLogScreen(ListScreen):
    KEYMAP = LIST_KEYS | {
        "open": ["enter"],
        "filter": ["/"],
        "cycle_source": ["s"],
        "toggle_server": ["R"],
        "toggle_node_scope": ["a"],
        "refresh": ["r"],
        "load_more": ["m"],
    }
    SCREEN_NAME = "event_log"
    TITLE_TEXT = "Event log"
    HELP = "(enter: jump · /: filter · s: source · a: scope · m: more · r: refresh · q: back)"

    def __init__(self, node_id: int | None = None) -> None:
        super().__init__()
        self._initial_node_id = node_id
        self.node_id = node_id
        self.source_filter = "all"
        self.search_text = ""
        self.limit = 200
        self.has_more = False
        self.server = False
        self._page_key = None
        self._events: list[dict] = []
        self._loading = False
        self._error = ""

    def do_toggle_server(self) -> None:
        if not self.store.is_replica:
            self.flash("no remote server for this database")
            return
        self.server = not self.server
        self._page_key = None
        self.reload(0)

    def _fetch(self, key: tuple[str, int | None, str, str], before_id: int | None = None) -> None:
        from treenode.core.remote_sync import fetch_remote_events

        self._page_key = key
        self._loading = True
        self._error = ""
        if before_id is None:
            self._events = []
            self.has_more = False
        url, node_id, source, query = key
        app = self.tapp

        async def request():
            try:
                rows, more = await asyncio.to_thread(
                    fetch_remote_events, url, node_id=node_id, source=source, query=query,
                    before_id=before_id, auth=app.sync_auth, ca_cert=app.sync_ca_cert,
                    transport=app.sync_transport,
                )
            except (TreenodeError, OSError) as exc:
                if key != self._page_key:
                    return
                self._error = str(exc)
                self.flash(self._error, error=True)
            else:
                if key != self._page_key:
                    return
                self._events.extend(rows)
                self.has_more = more
            self._loading = False
            self.reload()

        self.run_worker(request(), group="history", exclusive=True)

    def empty_text(self) -> str:
        if self.search_text or self.source_filter != "all" or self.node_id is not None:
            return "(no matching events)"
        return "(no events yet)"

    def _update_title(self) -> None:
        parts = [self.TITLE_TEXT]
        if self.store.is_replica:
            parts.append("[server · R local]" if self.server else "[local · R server]")
        if self.server and self._loading:
            parts.append("loading…")
        if self.node_id is not None:
            row = self.store.get("node", self.node_id)
            nlabel = row["name"] if row is not None else f"#{self.node_id}"
            parts.append(f"— {nlabel}")
        if self.source_filter != "all":
            parts.append(f"[{self.source_filter}]")
        if self.search_text:
            parts.append(f"[filter: {self.search_text}]")
        if self.has_more:
            parts.append("[more: m]")
        self.set_title(" ".join(parts) + f"   {self.HELP}")

    def load(self) -> list[tuple[Any, Text]]:
        self.store.sync()
        if self.node_id is not None:
            self.node_id, = self.store.resolve_node_ids([self.node_id])
        url = self.store.remote_url()
        if self.server and url:
            key = (url, self.node_id, self.source_filter, self.search_text)
            if self.node_id is not None and self.node_id < 0:
                self._page_key = None
                self.has_more = self._loading = False
                self._update_title()
                return [(None, Text("Sync this new node before viewing server history."))]
            if key != self._page_key:
                self._fetch(key)
            rows = self._events
            if not rows and self._error:
                self._update_title()
                return [(None, Text(f"{self._error} · r retry · R local", "red"))]
        else:
            rows = self.store.event_log(
                node_id=self.node_id,
                source=self.source_filter,
                query=self.search_text or None,
                limit=self.limit + 1,
            )
            self.has_more = len(rows) > self.limit
            rows = rows[:self.limit]
        self._update_title()
        out = []
        for ev in rows:
            src = _short_source(ev["source"])
            src_style = "cyan" if src == "web" else "green" if src == "tui" else "dim"
            t = Text()
            t.append(f"{_when(ev['created_at'])}  ", style="dim")
            t.append(f"[{src:<3}]  ", style=src_style)
            t.append(ev["label"], style="bold")
            nodes = ev.get("nodes") or []
            if nodes:
                shown = ", ".join(n["name"] for n in nodes[:4])
                extra = ev.get("node_count", len(nodes)) - min(len(nodes), 4)
                if extra > 0:
                    shown += f" (+{extra} more)"
                t.append(f"  · {shown}", style="dim")
            out.append((ev, t))
        return out

    def do_open(self) -> None:
        ev = self.current
        if ev is None:
            return
        for n in ev.get("nodes") or []:
            nid = n.get("id")
            if not isinstance(nid, int):
                continue
            nid, = self.store.resolve_node_ids([nid])
            if self.store.index.is_live(nid):
                self.tapp.goto_node(nid)
                return
        self.flash("no live node for this event")

    async def do_filter(self) -> None:
        v = await self.ask("Filter log (blank clears):", self.search_text)
        if v is None:
            return
        self.search_text = v.strip()
        self.reload(0)

    def do_cycle_source(self) -> None:
        order = ("all", "tui", "web")
        self.source_filter = order[(order.index(self.source_filter) + 1) % len(order)]
        self.reload(0)
        self.flash(f"source: {self.source_filter}")

    def do_toggle_node_scope(self) -> None:
        if self.node_id is not None:
            self.node_id = None
            self.reload(0)
            self.flash("showing all events")
        elif self._initial_node_id is not None:
            self.node_id = self._initial_node_id
            self.reload(0)
            self.flash("filtered to node")
        else:
            ev = self.current
            if ev and ev.get("nodes"):
                self.node_id = ev["nodes"][0]["id"]
                self.reload(0)
                self.flash(f"filtered to {ev['nodes'][0]['name']!r}")
            else:
                self.flash("this event has no node to filter on")

    def do_refresh(self) -> None:
        if self.server:
            self._page_key = None
            self.reload(0)
        else:
            self.reload(self.lst.cursor)
            self.flash("refreshed")

    def do_load_more(self) -> None:
        if not self.has_more:
            self.flash("end of event log")
            return
        if self.server:
            if not self._loading and self._events and self._page_key:
                self._fetch(self._page_key, self._events[-1]["id"])
                self._update_title()
            return
        self.limit += 200
        self.reload(self.lst.cursor)
        self.flash(f"showing up to {self.limit} events")


# ---- check results -------------------------------------------------------------------------------

class CheckScreen(ListScreen):
    KEYMAP = LIST_KEYS | UNDO_KEYS | {"open": ["enter"], "repair": ["R"]}
    SCREEN_NAME = "check"
    TITLE_TEXT = "Integrity check"
    HELP = "(enter: show affected nodes · R: repair all · u/ctrl+r · q: back)"

    def __init__(self, issues: list[Issue]):
        super().__init__()
        self.issues = issues

    def load(self) -> list[tuple[Any, Text]]:
        out = []
        for i in self.issues:
            t = Text("✓ fixable  " if i.repairable else "! manual   ",
                     style="green" if i.repairable else "bold red")
            t.append(i.message)
            out.append((i, t))
        return out

    def do_open(self) -> None:
        i = self.current
        if i is None:
            return
        live = [n for n in i.ids if self.store.index.is_live(n)]
        if not live:
            raise ValidationError("no live nodes to show for this issue")
        self.app.push_screen(SearchResultsScreen(i.kind, live, title="Affected", fixed=True))

    def do_repair(self) -> None:
        from treenode.core.check import check, repair
        repair(self.store)
        self.issues = check(self.store)
        self.flash("repaired" + ("" if not self.issues else f"; {len(self.issues)} issue(s) need manual fixing"))
        self.reload()

    def do_undo(self) -> None:
        from treenode.core.check import check
        label = self.store.undo()
        self.issues = check(self.store)
        self.flash(f"undid: {label}" if label else "nothing to undo")
        self.reload()

    def do_redo(self) -> None:
        from treenode.core.check import check
        label = self.store.redo()
        self.issues = check(self.store)
        self.flash(f"redid: {label}" if label else "nothing to redo")
        self.reload()


# ---- sync conflicts -------------------------------------------------------------------------

def _conflict_preview(c: dict[str, Any]) -> str:
    p = c.get("payload") or {}
    if not isinstance(p, dict):
        return ""
    if "notes" in p and isinstance(p["notes"], str):
        first = p["notes"].strip().splitlines()[0] if p["notes"].strip() else "(empty)"
        return f"notes: {first[:60]}"
    if "name" in p and isinstance(p["name"], str):
        return f"name: {p['name'][:60]}"
    if "value" in p:
        return f"value: {str(p['value'])[:60]}"
    if "label" in p and isinstance(p["label"], str):
        return p["label"][:60]
    nid = p.get("node_id")
    if nid is not None:
        return f"node #{nid}"
    return ""


def _conflict_copy_text(c: dict[str, Any]) -> str:
    import json
    p = c.get("payload") or {}
    if isinstance(p, dict):
        if isinstance(p.get("notes"), str):
            return p["notes"]
        if isinstance(p.get("name"), str) and c.get("op_type") == "node.rename":
            return p["name"]
    return json.dumps(p, ensure_ascii=False, indent=2)


class ConflictsScreen(ListScreen):
    KEYMAP = LIST_KEYS | {
        "open": ["enter"],
        "yank": ["y"],
        "dismiss": ["d"],
        "clear": ["C", "D"],
        "refresh": ["r"],
    }
    SCREEN_NAME = "conflicts"
    TITLE_TEXT = "Sync conflicts"
    HELP = "(enter: jump/inspect · y: copy superseded value · d: dismiss · C: clear all · q: back)"

    def empty_text(self) -> str:
        return "(no sync conflicts)"

    def load(self) -> list[tuple[Any, Text]]:
        self.store.sync()
        rows = self.store.list_conflicts(limit=200)
        out: list[tuple[Any, Text]] = []
        for c in rows:
            t = Text()
            t.append(f"{_when(c['created_at'])}  ", style="dim")
            t.append(f"{c['op_type']}  ", style="bold yellow")
            t.append(c["reason"], style="red")
            prev = _conflict_preview(c)
            if prev:
                t.append(f"  · {prev}", style="dim")
            out.append((c, t))
        return out

    def do_open(self) -> None:
        c = self.current
        if c is None:
            return
        p = c.get("payload") or {}
        nid = p.get("node_id") if isinstance(p, dict) else None
        if isinstance(nid, int) and self.store.index.is_live(nid):
            self.tapp.goto_node(nid)
            return
        prev = _conflict_preview(c)
        self.flash(f"{c['op_type']}: {c['reason']}" + (f" ({prev})" if prev else ""))

    def do_yank(self) -> None:
        c = self.current
        if c is None:
            return
        text = _conflict_copy_text(c)
        self.tapp.copy_to_system(text)
        self.flash("copied superseded value to clipboard")

    def do_dismiss(self) -> None:
        c = self.current
        if c is None:
            return
        self.store.dismiss_conflict(c["id"])
        self.reload(self.lst.cursor)
        self.update_info()
        self.flash("conflict dismissed")

    async def do_clear(self) -> None:
        n = self.store.conflict_count()
        if n == 0:
            self.flash("no conflicts to clear")
            return
        if await self.confirm(f"Dismiss all {n} sync conflict(s)?"):
            self.store.clear_conflicts()
            self.reload(0)
            self.update_info()
            self.flash("all conflicts dismissed")

    def do_refresh(self) -> None:
        self.reload(self.lst.cursor)
        self.flash("refreshed")
