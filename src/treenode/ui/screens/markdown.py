"""Full-screen Markdown viewer using Textual's MarkdownViewer widget."""

from pathlib import PurePath

from textual.app import ComposeResult
from textual.widgets import MarkdownViewer

from treenode.core import ops
from treenode.ui.base import BaseScreen
from treenode.ui.keymap import LIST_KEYS

MARKDOWN_KEYS: dict[str, list[str]] = LIST_KEYS | {
    "edit": ["E", "e"],
    "toggle_toc": ["t"],
    "undo": ["u"],
    "redo": ["ctrl+r"],
}

EMPTY_NOTES_MD = "*No notes yet — press `E` to edit in `$EDITOR`.*"
EMPTY_FIELD_MD = "*Empty — press `E` to edit in `$EDITOR`.*"


class _NodeMarkdownViewer(MarkdownViewer):
    """MarkdownViewer that handles intra-document anchors and opens external
    URLs via TreenodeApp.open_url instead of trying to load them as files."""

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
        if href.startswith("#"):
            self.document.goto_anchor(href[1:])
            return
        scr = self.screen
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

    def _load_content(self) -> tuple[str, str] | None:
        """Return (title, raw_markdown), or None if the node/field no longer exists."""
        store = self.store
        if not store.index.is_live(self.node_id):
            return None
        node = store.get("node", self.node_id)
        if node is None:
            return None
        if self.field_def_id is None:
            title = f"Markdown — {node['name']}   (E: edit · t: toc · q: back)"
            return title, node["notes"]
        defs = {d.id: d for d in ops.node_fields(store, self.node_id)}
        fdef = defs.get(self.field_def_id)
        if fdef is None:
            return None
        vals = ops.node_values(store, self.node_id)
        raw = vals.get(self.field_def_id) or ""
        title = f"Markdown — {node['name']} · {fdef.name}   (E: edit · t: toc · q: back)"
        return title, str(raw)

    def _display_markdown(self, raw: str) -> str:
        if raw.strip():
            return raw
        return EMPTY_NOTES_MD if self.field_def_id is None else EMPTY_FIELD_MD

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
        self.reload()
        self.focus_main()

    async def _reload_async(self) -> None:
        loaded = self._load_content()
        if loaded is None:
            self.dismiss(None)
            return
        title, raw = loaded
        self.set_title(title)
        await self.viewer.document.update(self._display_markdown(raw))

    def reload(self) -> None:
        loaded = self._load_content()
        if loaded is None:
            self.dismiss(None)
            return
        self.set_title(loaded[0])
        self.run_worker(self._reload_async(), exclusive=True, group="md-reload")

    def open_markdown_link(self, href: str) -> None:
        if "://" in href or href.startswith("mailto:"):
            self.tapp.open_url(href)
            self.flash(f"opening {href}")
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
