"""Core widgets: RowList (virtual line-rendered list), TreeView, StatusBar."""

from collections.abc import Callable
from typing import Protocol

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.geometry import Size
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.widgets import Static


class RowList(ScrollView, can_focus=True):
    """A cursor-driven list that renders only visible rows (Line API).
    Subclasses may override `row_count` / `get_row` to supply rows lazily."""

    DEFAULT_CSS = """
    RowList {
        height: 1fr; background: $surface; overflow-x: hidden; scrollbar-size-vertical: 1;
        scrollbar-background: #000000; scrollbar-background-hover: #000000;
        scrollbar-background-active: #000000; scrollbar-color: #333333;
        scrollbar-color-hover: #555555; scrollbar-color-active: #777777;
    }
    RowList > .rowlist--cursor { background: $accent 45%; text-style: bold; }
    RowList > .rowlist--selected { background: $secondary 35%; }
    RowList > .rowlist--empty { color: $text-muted; text-style: italic; }
    """
    COMPONENT_CLASSES = {"rowlist--cursor", "rowlist--selected", "rowlist--empty"}

    def __init__(self, *, empty_text: str = "(empty)", id: str | None = None):
        super().__init__(id=id)
        self._rows: list[Text] = []
        self.cursor = 0
        self.empty_text = empty_text
        self.show_marks = False
        self.on_cursor_moved: Callable[[], None] | None = None
        self.on_row_clicked: Callable[[int], None] | None = None
        self.on_row_activated: Callable[[int], None] | None = None

    # ---- data ---------------------------------------------------------------

    def row_count(self) -> int:
        return len(self._rows)

    def get_row(self, index: int) -> Text:
        return self._rows[index]

    def is_marked(self, index: int) -> bool:
        return False

    def set_rows(self, rows: list[Text], cursor: int | None = None) -> None:
        self._rows = rows
        self._after_change(cursor)

    def _after_change(self, cursor: int | None = None) -> None:
        if cursor is not None:
            self.cursor = cursor
        n = self.row_count()
        self.cursor = max(0, min(self.cursor, n - 1)) if n else 0
        self.virtual_size = Size(self.size.width, n)
        self.refresh()
        self.call_after_refresh(self.scroll_to_cursor)

    # ---- cursor ---------------------------------------------------------------

    @property
    def page_height(self) -> int:
        return max(1, self.scrollable_content_region.height)

    def move_cursor(self, index: int) -> None:
        n = self.row_count()
        if not n:
            return
        index = max(0, min(index, n - 1))
        if index != self.cursor:
            self.cursor = index
            self.refresh()
            if self.on_cursor_moved:
                self.on_cursor_moved()
        self.scroll_to_cursor()

    def move_by(self, delta: int) -> None:
        self.move_cursor(self.cursor + delta)

    def scroll_to_cursor(self) -> None:
        top = round(self.scroll_offset.y)
        h = self.page_height
        if self.cursor < top:
            self.scroll_to(y=self.cursor, animate=False, immediate=True)
        elif self.cursor >= top + h:
            self.scroll_to(y=self.cursor - h + 1, animate=False, immediate=True)

    def _set_scroll_y(self, y: int) -> int:
        max_y = max(0, self.row_count() - self.page_height)
        target = max(0, min(y, max_y))
        self.scroll_to(y=target, animate=False, immediate=True)
        return target

    def center_cursor(self) -> None:
        if self.row_count():
            self._set_scroll_y(self.cursor - self.page_height // 2)

    def cursor_to_top(self) -> None:
        if self.row_count():
            self._set_scroll_y(self.cursor)

    def cursor_to_bottom(self) -> None:
        if self.row_count():
            self._set_scroll_y(self.cursor - self.page_height + 1)

    def scroll_viewport(self, delta: int) -> None:
        n = self.row_count()
        if not n:
            return
        h = self.page_height
        top = self._set_scroll_y(round(self.scroll_offset.y) + delta)
        if self.cursor < top:
            self.cursor = top
            self.refresh()
            if self.on_cursor_moved:
                self.on_cursor_moved()
        elif self.cursor >= top + h:
            self.cursor = min(n - 1, top + h - 1)
            self.refresh()
            if self.on_cursor_moved:
                self.on_cursor_moved()

    def move_to_viewport_top(self, offset: int = 0) -> None:
        n = self.row_count()
        if not n:
            return
        top = round(self.scroll_offset.y)
        bottom = min(n - 1, top + self.page_height - 1)
        self.move_cursor(min(bottom, top + max(0, offset)))

    def move_to_viewport_bottom(self, offset: int = 0) -> None:
        n = self.row_count()
        if not n:
            return
        top = round(self.scroll_offset.y)
        bottom = min(n - 1, top + self.page_height - 1)
        self.move_cursor(max(top, bottom - max(0, offset)))

    def on_resize(self, event: events.Resize) -> None:
        self.virtual_size = Size(self.size.width, self.row_count())
        self.scroll_to_cursor()

    def on_click(self, event: events.Click) -> None:
        idx = event.y + round(self.scroll_offset.y)
        if 0 <= idx < self.row_count():
            self.move_cursor(idx)
            if self.on_row_clicked is not None:
                self.on_row_clicked(idx)
            elif event.chain >= 2 and self.on_row_activated is not None:
                self.on_row_activated(idx)

    # ---- rendering ------------------------------------------------------------

    def render_line(self, y: int) -> Strip:
        width = self.scrollable_content_region.width or self.size.width
        idx = y + round(self.scroll_offset.y)
        base = self.rich_style
        n = self.row_count()
        if n == 0 and y == 0:
            t = Text(self.empty_text, style=self.get_component_rich_style("rowlist--empty"))
            return self._strip(t, width, base)
        if idx >= n:
            return Strip.blank(width, base)
        text = self.get_row(idx).copy()
        line_style = Style()
        marked = self.is_marked(idx)
        if self.show_marks:
            text = Text.assemble(("●" if marked else " ", "bold magenta"), text)
        if marked:
            line_style += self.get_component_rich_style("rowlist--selected")
        if idx == self.cursor:
            line_style += self.get_component_rich_style("rowlist--cursor")
        return self._strip(text, width, base, line_style)

    def _strip(self, text: Text, width: int, base: Style, line_style: Style | None = None) -> Strip:
        text.no_wrap = True
        text.overflow = "ellipsis"
        text.truncate(width, overflow="ellipsis", pad=True)
        under = base + line_style if line_style else base
        segs = list(text.render(self.app.console, end=""))
        strip = Strip([Segment(s.text, under + s.style if s.style else under, s.control)
                       for s in segs])
        return strip.crop_extend(0, width, under)


class TreeSource(Protocol):
    def children(self, item_id: int | None) -> list[int]: ...
    def has_children(self, item_id: int) -> bool: ...
    def parent(self, item_id: int) -> int | None: ...
    def exists(self, item_id: int) -> bool: ...
    def label(self, item_id: int) -> Text: ...
    def expanded_ids(self) -> set[int]: ...
    def set_expanded(self, item_id: int, expanded: bool) -> None: ...


class TreeView(RowList):
    """Flattened view of the expanded part of a tree, with lazy labels."""

    def __init__(self, source: TreeSource, *, id: str | None = None, empty_text: str = "(empty)"):
        super().__init__(id=id, empty_text=empty_text)
        self.source = source
        self.root: int | None = None
        self.items: list[tuple[int, int]] = []     # (id, depth)
        self._pos: dict[int, int] = {}
        self._labels: dict[int, Text] = {}
        self.expanded: set[int] = set()
        self.marked: set[int] = set()
        self.indent = 2
        self.show_marks = True

    # ---- structure ----------------------------------------------------------------

    def rebuild(self, keep: int | None = None) -> None:
        """Recompute visible rows; keep cursor on `keep` (default: current item)."""
        if keep is None:
            keep = self.cursor_id
        old_cursor = self.cursor
        self.expanded = self.source.expanded_ids()
        self._labels.clear()
        if self.root is not None and not self.source.exists(self.root):
            self.root = None
        items: list[tuple[int, int]] = []
        stack = [(c, 0) for c in reversed(self.source.children(self.root))]
        while stack:
            nid, d = stack.pop()
            items.append((nid, d))
            if nid in self.expanded:
                stack.extend((c, d + 1) for c in reversed(self.source.children(nid)))
        self.items = items
        self._pos = {nid: i for i, (nid, _) in enumerate(items)}
        prepare = getattr(self.source, "prepare", None)
        if prepare is not None:
            prepare([nid for nid, _ in items])
        cursor = self._pos.get(keep) if keep is not None else None
        self._after_change(cursor if cursor is not None else min(old_cursor, max(0, len(items) - 1)))

    def refresh_labels(self) -> None:
        self._labels.clear()
        self.refresh()

    def row_count(self) -> int:
        return len(self.items)

    def get_row(self, index: int) -> Text:
        nid, depth = self.items[index]
        lab = self._labels.get(nid)
        if lab is None:
            if self.source.has_children(nid):
                marker = "▾ " if nid in self.expanded else "▸ "
            else:
                marker = "  "
            lab = Text.assemble((" " * (depth * self.indent) + marker, "dim"), self.source.label(nid))
            self._labels[nid] = lab
        return lab

    def is_marked(self, index: int) -> bool:
        return self.items[index][0] in self.marked

    @property
    def cursor_id(self) -> int | None:
        if 0 <= self.cursor < len(self.items):
            return self.items[self.cursor][0]
        return None

    def index_of(self, item_id: int) -> int | None:
        return self._pos.get(item_id)

    def depth_of(self, index: int) -> int:
        return self.items[index][1]

    def reveal(self, item_id: int) -> bool:
        """Expand ancestors (below root) so item is visible, and move to it."""
        if not self.source.exists(item_id):
            return False
        i = self._pos.get(item_id)
        if i is not None:  # already visible: no rebuild needed
            self.move_cursor(i)
            return True
        chain = []
        p = self.source.parent(item_id)
        while p is not None and p != self.root:
            chain.append(p)
            p = self.source.parent(p)
        if p != self.root:  # not under the hoisted root
            return False
        for a in chain:
            if a not in self.expanded:
                self.source.set_expanded(a, True)
        self.rebuild(keep=item_id)
        return self.cursor_id == item_id

    def set_expanded(self, item_id: int, expanded: bool) -> None:
        if not self.source.has_children(item_id) and expanded:
            return
        self.source.set_expanded(item_id, expanded)
        self.rebuild(keep=item_id)


class StatusBar(Static):
    DEFAULT_CSS = """
    StatusBar { height: 1; background: $panel; color: $text; padding: 0 1; }
    StatusBar.-error { background: $error 60%; }
    """

    def __init__(self) -> None:
        super().__init__("")
        self.message = ""
        self.info = ""
        self.error = False

    def set(self, message: str | None = None, info: str | None = None, error: bool = False) -> None:
        if message is not None:
            self.message = message
            self.error = error
        if info is not None:
            self.info = info
        self.set_class(self.error and bool(self.message), "-error")
        self._draw()

    def on_resize(self) -> None:
        self._draw()

    def _draw(self) -> None:
        width = max(10, self.size.width - 2)
        info = self.info
        msg_w = max(0, width - len(info) - 1)
        msg = self.message.replace("\n", " ")
        if len(msg) > msg_w:
            msg = (msg[: msg_w - 1] + "…") if msg_w > 0 else ""
        self.update(Text(msg.ljust(msg_w)) + Text(" ") + Text(info, style="bold"))
