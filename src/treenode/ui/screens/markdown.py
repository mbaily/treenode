"""Full-screen Markdown viewer using Textual's MarkdownViewer widget, with
internal wiki-link navigation, link picker, backlinks, and back/forward history."""

from pathlib import PurePath

from textual.app import ComposeResult
from textual.widgets import MarkdownViewer

from treenode.core import ops, wikilinks
from treenode.core.wikilinks import DocLink, ResolvedLink
from treenode.ui.base import BaseScreen
from treenode.ui.keymap import LIST_KEYS
from treenode.ui.screens.picker import PickerScreen, PickItem

MARKDOWN_KEYS: dict[str, list[str]] = LIST_KEYS | {
    "help": ["f1", "?"],
    "edit": ["E", "e"],
    "toggle_toc": ["t"],
    "follow_link": ["f", "g f", "enter"],
    "backlinks": ["b"],
    "goto_tree": ["g d"],
    "jump_back": ["ctrl+o"],
    "jump_forward": ["tab"],
    "undo": ["u"],
    "redo": ["ctrl+r"],
}

EMPTY_NOTES_MD = "*No notes yet — press `E` to edit in `$EDITOR`.*"
EMPTY_FIELD_MD = "*Empty — press `E` to edit in `$EDITOR`.*"


class _NodeMarkdownViewer(MarkdownViewer):
    """MarkdownViewer that handles wiki links, intra-document anchors, and
    external URLs via TreenodeApp.open_url instead of loading local files."""

    DEFAULT_CSS = """
    _NodeMarkdownViewer {
        height: 1fr;
        background: #000000;
    }
    _NodeMarkdownViewer Markdown {
        background: #000000;
        padding: 1 2;
    }
    _NodeMarkdownViewer MarkdownTableOfContents {
        background: $panel;
        border-right: solid $primary 30%;
        width: 30;
    }
    """

    async def go(self, location: str | PurePath) -> None:
        href = str(location).strip()
        if not href:
            return
        scr = self.screen
        if href.startswith(wikilinks.WIKI_SCHEME):
            if isinstance(scr, MarkdownScreen):
                try:
                    idx = int(href[len(wikilinks.WIKI_SCHEME):])
                    res = scr._wiki_links[idx]
                except (ValueError, IndexError):
                    scr.flash("link is no longer valid", error=True)
                    return
                scr.invoke(scr.activate_wikilink, res)
            return
        if href.startswith("#"):
            if isinstance(scr, MarkdownScreen):
                scr.goto_heading(href[1:])
            else:
                self.document.goto_anchor(wikilinks.heading_slug(href[1:]))
            return
        if isinstance(scr, MarkdownScreen):
            scr.open_markdown_link(href)


class MarkdownScreen(BaseScreen):
    KEYMAP = MARKDOWN_KEYS
    SCREEN_NAME = "markdown"

    def __init__(self, node_id: int, *, field_def_id: int | None = None):
        super().__init__()
        self.node_id = node_id
        self.field_def_id = field_def_id
        self._initial_md: str = ""
        self._raw_markdown: str = ""
        self._wiki_links: list[ResolvedLink] = []
        self._history: list[tuple[int, int | None]] = [(node_id, field_def_id)]
        self._hist_pos: int = 0

    def _is_entry_live(self, node_id: int, field_def_id: int | None) -> bool:
        if not self.store.index.is_live(node_id):
            return False
        if field_def_id is None:
            return True
        return any(d.id == field_def_id for d in ops.node_fields(self.store, node_id))

    def _load_content(self) -> tuple[str, str] | None:
        """Return (title, raw_markdown), or None if the node/field no longer exists."""
        store = self.store
        if not store.index.is_live(self.node_id):
            return None
        node = store.get("node", self.node_id)
        if node is None:
            return None
        hint = "(E: edit · f: links · b: backlinks · t: toc · ?: help · q: back)"
        if self.field_def_id is None:
            title = f"Markdown — {node['name']}   {hint}"
            return title, node["notes"]
        defs = {d.id: d for d in ops.node_fields(store, self.node_id)}
        fdef = defs.get(self.field_def_id)
        if fdef is None:
            return None
        vals = ops.node_values(store, self.node_id)
        raw = vals.get(self.field_def_id) or ""
        title = f"Markdown — {node['name']} · {fdef.name}   {hint}"
        return title, str(raw)

    def _display_markdown(self, raw: str) -> str:
        self._raw_markdown = raw
        if not raw.strip():
            self._wiki_links = []
            return EMPTY_NOTES_MD if self.field_def_id is None else EMPTY_FIELD_MD
        rewritten, self._wiki_links = wikilinks.rewrite_for_tui(self.store, self.node_id, raw)
        return rewritten

    def compose_body(self) -> ComposeResult:
        loaded = self._load_content()
        self._initial_md = self._display_markdown(loaded[1]) if loaded is not None else ""
        yield _NodeMarkdownViewer(
            self._initial_md,
            show_table_of_contents=False,
            open_links=False,
            id="md-viewer",
        )

    @property
    def viewer(self) -> _NodeMarkdownViewer:
        return self.query_one("#md-viewer", _NodeMarkdownViewer)

    def focus_main(self) -> None:
        try:
            self.viewer.document.focus()
        except Exception:
            pass

    def on_mount(self) -> None:
        super().on_mount()
        loaded = self._load_content()
        if loaded is None:
            self.dismiss(None)
            return
        self.set_title(loaded[0])
        self.focus_main()

    def on_screen_resume(self) -> None:
        self.focus_main()

    def goto_heading(self, heading: str) -> bool:
        """Scroll to a heading in the current document; flashes error if missing."""
        doc = self.viewer.document
        candidates = [wikilinks.heading_slug(heading), heading.strip().lower()]
        for anchor in candidates:
            if anchor and doc.goto_anchor(anchor):
                return True
        self.flash(f"heading not found: #{heading}", error=True)
        return False

    async def _reload_async(self, *, scroll_top: bool = False, heading: str | None = None) -> None:
        loaded = self._load_content()
        if loaded is None:
            self.dismiss(None)
            return
        title, raw = loaded
        self.set_title(title)
        await self.viewer.document.update(self._display_markdown(raw))
        if heading:
            self.goto_heading(heading)
        elif scroll_top:
            self.viewer.scroll_home(animate=False)

    def reload(self) -> None:
        loaded = self._load_content()
        if loaded is None:
            self.dismiss(None)
            return
        self.set_title(loaded[0])
        self.run_worker(self._reload_async(), exclusive=True, group="md-reload")

    async def navigate_to(
        self,
        node_id: int,
        *,
        field_def_id: int | None = None,
        heading: str | None = None,
        record: bool = True,
    ) -> None:
        """Load another node (or text field) in-place inside the viewer."""
        if not self._is_entry_live(node_id, field_def_id):
            self.flash("target node is not in the tree", error=True)
            return
        if record:
            del self._history[self._hist_pos + 1:]
            entry = (node_id, field_def_id)
            if not self._history or self._history[-1] != entry:
                self._history.append(entry)
            self._history = self._history[-100:]
            self._hist_pos = len(self._history) - 1
        self.node_id = node_id
        self.field_def_id = field_def_id
        await self._reload_async(scroll_top=True, heading=heading)

    async def activate_wikilink(self, res: ResolvedLink) -> None:
        """Follow a wiki link (re-resolved against live store state)."""
        fresh = wikilinks.resolve_wikilink(self.store, self.node_id, res.link)
        if fresh.status == "self_anchor":
            if fresh.heading:
                self.goto_heading(fresh.heading)
            return
        if fresh.status == "ok" and fresh.node_id is not None:
            if fresh.node_id == self.node_id and self.field_def_id is None:
                if fresh.heading:
                    self.goto_heading(fresh.heading)
                else:
                    self.flash("already viewing this node")
                return
            await self.navigate_to(fresh.node_id, heading=fresh.heading)
            return
        if fresh.status == "ambiguous":
            idx = self.store.index
            items = [
                PickItem(cid, idx.get(cid).name, idx.path(cid))
                for cid in fresh.candidates
                if idx.is_live(cid)
            ]
            chosen = await self.app.push_screen_wait(
                PickerScreen(f"Choose target for {fresh.link.raw}", items, allow_fuzzy=False)
            )
            if chosen is not None:
                await self.navigate_to(chosen, heading=fresh.heading)
            return
        # broken
        if fresh.can_create and fresh.create_name and not self.store.readonly:
            where = (
                self.store.index.path(fresh.create_parent_id)
                if fresh.create_parent_id is not None
                else "top level"
            )
            if await self.confirm(f"Create node {fresh.create_name!r} under {where}?"):
                new_id = ops.create_node(self.store, fresh.create_name, fresh.create_parent_id)
                self.flash(f"created {fresh.create_name!r}")
                await self.navigate_to(new_id)
            return
        self.flash(f"unresolved link: {fresh.link.raw}", error=True)

    def open_markdown_link(self, href: str) -> None:
        from urllib.parse import urlsplit

        scheme = urlsplit(href.strip()).scheme.lower()
        if scheme in ("http", "https", "mailto", "ftp"):
            self.tapp.open_url(href.strip())
            self.flash(f"opening {href.strip()}")
        else:
            self.flash(f"unsupported link: {href}", error=True)

    # ---- scrolling (vim keys) -----------------------------------------------------

    def do_cursor_down(self) -> None:
        self.viewer.scroll_relative(y=1, animate=False)

    def do_cursor_up(self) -> None:
        self.viewer.scroll_relative(y=-1, animate=False)

    def do_half_page_down(self) -> None:
        step = max(1, self.viewer.size.height // 2)
        self.viewer.scroll_relative(y=step, animate=False)

    def do_half_page_up(self) -> None:
        step = max(1, self.viewer.size.height // 2)
        self.viewer.scroll_relative(y=-step, animate=False)

    def do_page_down(self) -> None:
        step = max(1, self.viewer.size.height - 2)
        self.viewer.scroll_relative(y=step, animate=False)

    def do_page_up(self) -> None:
        step = max(1, self.viewer.size.height - 2)
        self.viewer.scroll_relative(y=-step, animate=False)

    def do_top(self) -> None:
        self.viewer.scroll_home(animate=False)

    def do_bottom(self) -> None:
        self.viewer.scroll_end(animate=False)

    # ---- actions ------------------------------------------------------------------

    def do_toggle_toc(self) -> None:
        v = self.viewer
        v.show_table_of_contents = not v.show_table_of_contents
        self.flash("table of contents shown" if v.show_table_of_contents else "table of contents hidden")

    async def do_follow_link(self) -> None:
        links = wikilinks.extract_document_links(self.store, self.node_id, self._raw_markdown)
        if not links:
            self.flash("no links in this document")
            return
        idx = self.store.index
        items: list[PickItem] = []
        for dl in links:
            if dl.kind == "wiki" and dl.resolved is not None:
                res = dl.resolved
                if res.status == "ok" and res.node_id is not None:
                    path = idx.path(res.node_id)
                    note = f"#{res.heading}" if res.heading else ""
                elif res.status == "self_anchor":
                    path = ""
                    note = "heading in this note"
                elif res.status == "ambiguous":
                    path = ""
                    note = f"ambiguous ({len(res.candidates)} matches)"
                else:
                    path = ""
                    note = (
                        "unresolved (enter to create)"
                        if (res.can_create and not self.store.readonly)
                        else "unresolved"
                    )
                items.append(PickItem(dl, dl.label, path, note))
            elif dl.kind == "anchor":
                items.append(PickItem(dl, dl.label, "", f"heading ({dl.href})"))
            elif dl.kind == "url":
                items.append(PickItem(dl, dl.label, dl.href, "url"))
            else:
                items.append(PickItem(dl, dl.label, dl.href, "unsupported"))
        chosen: DocLink | None = await self.app.push_screen_wait(
            PickerScreen("Follow link", items)
        )
        if chosen is None:
            return
        if chosen.kind == "wiki" and chosen.resolved is not None:
            await self.activate_wikilink(chosen.resolved)
        elif chosen.kind == "anchor":
            self.goto_heading(chosen.href[1:])
        else:
            self.open_markdown_link(chosen.href)

    async def do_backlinks(self) -> None:
        bls = wikilinks.backlinks(self.store, self.node_id)
        if not bls:
            self.flash("no backlinks to this node")
            return
        idx = self.store.index
        items = [
            PickItem(
                bl,
                idx.get(bl.source_id).name,
                idx.path(bl.source_id),
                f"field: {bl.field_name}" if bl.field_name else "notes",
            )
            for bl in bls
        ]
        name = idx.get(self.node_id).name
        chosen = await self.app.push_screen_wait(PickerScreen(f"Backlinks to {name}", items))
        if chosen is not None:
            await self.navigate_to(chosen.source_id, field_def_id=chosen.field_def_id)

    def do_goto_tree(self) -> None:
        if not self.store.index.is_live(self.node_id):
            self.flash("node is not in the tree", error=True)
            return
        self.tapp.goto_node(self.node_id)

    async def do_jump_back(self) -> None:
        pos = self._hist_pos
        while pos > 0:
            pos -= 1
            nid, fid = self._history[pos]
            if self._is_entry_live(nid, fid) and (nid, fid) != (self.node_id, self.field_def_id):
                self._hist_pos = pos
                await self.navigate_to(nid, field_def_id=fid, record=False)
                return
        self.flash("at start of history")

    async def do_jump_forward(self) -> None:
        pos = self._hist_pos
        while pos < len(self._history) - 1:
            pos += 1
            nid, fid = self._history[pos]
            if self._is_entry_live(nid, fid) and (nid, fid) != (self.node_id, self.field_def_id):
                self._hist_pos = pos
                await self.navigate_to(nid, field_def_id=fid, record=False)
                return
        self.flash("at end of history")

    async def do_edit(self) -> None:
        loaded = self._load_content()
        if loaded is None:
            self.dismiss(None)
            return
        _, current = loaded
        new = await self.tapp.edit_text(current)
        if new is not None and new != current:
            if self.field_def_id is None:
                ops.set_notes(self.store, self.node_id, new)
                self.flash("notes saved")
            else:
                ops.set_field_value(self.store, self.node_id, self.field_def_id, new)
                self.flash("saved")
            await self._reload_async()

    def do_undo(self) -> None:
        label = self.store.undo()
        self.flash(f"undid: {label}" if label else "nothing to undo")
        self.reload()

    def do_redo(self) -> None:
        label = self.store.redo()
        self.flash(f"redid: {label}" if label else "nothing to redo")
        self.reload()
