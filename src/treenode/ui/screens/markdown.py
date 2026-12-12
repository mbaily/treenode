"""Full-screen Markdown viewer for notes and text fields, with internal
wiki-link navigation, a link picker, backlinks, a table of contents and
back/forward history.

The document is rendered once by Rich's Markdown renderer into styled lines
and drawn with Textual's Line API, so only the visible lines are painted.
(Textual's own MarkdownViewer builds a widget per block: a 1,000-line note
took over 3 seconds to open.) Links stay clickable: each link's style
carries an `@click` action that calls `MarkdownScreen.action_click_link`.
"""

import re
from dataclasses import dataclass
from typing import ClassVar

from markdown_it import MarkdownIt
from markdown_it.token import Token
from rich.console import Console
from rich.markdown import Heading as RichHeading
from rich.markdown import Markdown as RichMarkdown
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.geometry import Size
from textual.scroll_view import ScrollView
from textual.strip import Strip

from treenode.core import ops, wikilinks
from treenode.core.wikilinks import DocLink, ResolvedLink
from treenode.ui.base import BaseScreen
from treenode.ui.keymap import LIST_KEYS
from treenode.ui.screens.picker import PickerScreen, PickItem
from treenode.ui.widgets import RowList

MARKDOWN_KEYS: dict[str, list[str]] = LIST_KEYS | {
    "back": ["q"],
    "escape": ["escape"],
    "search_forward": ["/"],
    "search_next": ["n"],
    "search_prev": ["N"],
    "help": ["f1", "?"],
    "edit": ["E", "e"],
    "toggle_toc": ["t"],
    "jump_heading": ["T"],
    "follow_link": ["f", "g f", "enter"],
    "backlinks": ["b"],
    "goto_tree": ["g d"],
    "jump_back": ["ctrl+o"],
    "jump_forward": ["tab"],
    "undo": ["u"],
    "redo": ["ctrl+r"],
}

_MATCH_STYLE = Style(color="yellow", bgcolor="#3a2f00", bold=True)
_ACTIVE_MATCH_STYLE = Style(color="black", bgcolor="yellow", bold=True)


def _overlay_highlights(
    segs: list[Segment],
    spans: list[tuple[int, int, bool]],
) -> list[Segment]:
    """Overlay match highlights onto Rich Segments without losing link metadata."""
    if not spans:
        return segs
    out: list[Segment] = []
    pos = 0
    for seg in segs:
        text = seg.text
        n = len(text)
        seg_end = pos + n
        if n == 0 or not any(s < seg_end and e > pos for s, e, _ in spans):
            out.append(seg)
            pos = seg_end
            continue
        cur = pos
        for s, e, active in spans:
            if e <= cur:
                continue
            if s >= seg_end:
                break
            lo = max(cur, s)
            hi = min(seg_end, e)
            if lo > cur:
                out.append(Segment(text[cur - pos:lo - pos], seg.style, seg.control))
            if hi > lo:
                hl = _ACTIVE_MATCH_STYLE if active else _MATCH_STYLE
                st = (seg.style + hl) if seg.style is not None else hl
                out.append(Segment(text[lo - pos:hi - pos], st, seg.control))
            cur = hi
        if cur < seg_end:
            out.append(Segment(text[cur - pos:], seg.style, seg.control))
        pos = seg_end
    return out

EMPTY_NOTES_MD = "*No notes yet — press `E` to edit in `$EDITOR`.*"
EMPTY_FIELD_MD = "*Empty — press `E` to edit in `$EDITOR`.*"

PAD = 2  # blank columns left of the text


# ---- rendering ---------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class DocHeading:
    level: int
    text: str
    slug: str
    line: int   # first rendered line of the heading


class _LeftHeading(RichHeading):
    LEVEL_ALIGN: ClassVar = {f"h{i}": "left" for i in range(1, 7)}


class _RichMd(RichMarkdown):
    elements: ClassVar = RichMarkdown.elements | {"heading_open": _LeftHeading}


_PARSER = MarkdownIt().enable("strikethrough").enable("table")   # same rules Rich uses


def _plain(inline: Token) -> str:
    parts = [c.content for c in inline.children or () if c.type in ("text", "code_inline")]
    return "".join(parts).strip() or inline.content.strip()


def _ref_defs(env: dict) -> str:
    """Reference-style link definitions, re-appended to every section so
    `[text][ref]` links still resolve after the document is split."""
    lines = []
    for label, ref in (env.get("references") or {}).items():
        title = ref.get("title")
        lines.append(f"[{label}]: <{ref['href']}>" + (f' "{title}"' if title else ""))
    return "\n\n" + "\n".join(lines) if lines else ""


def render_markdown(console: Console, source: str, width: int
                    ) -> tuple[list[list[Segment]], list[DocHeading], list[str]]:
    """Render Markdown to lines of segments. Returns (lines, headings, link
    hrefs); a link's segments carry `@click` meta naming its href index.

    The source is split at top-level headings and each part rendered on its
    own, so every heading's line number is known exactly."""
    env: dict = {}
    tokens = _PARSER.parse(source, env)
    src_lines = source.split("\n")
    cuts: list[tuple[int, int, str]] = []   # (source line, level, text)
    for i, tok in enumerate(tokens):
        if tok.type == "heading_open" and tok.level == 0 and tok.map and i + 1 < len(tokens):
            cuts.append((tok.map[0], int(tok.tag[1]), _plain(tokens[i + 1])))
    bounds = [0] + [c[0] for c in cuts] + [len(src_lines)]
    refs = _ref_defs(env)
    options = console.options.update(width=width, highlight=False)

    lines: list[list[Segment]] = []
    headings: list[DocHeading] = []
    links: list[str] = []
    link_ids: dict[str, int] = {}
    for n in range(len(bounds) - 1):
        chunk = "\n".join(src_lines[bounds[n]:bounds[n + 1]])
        heading = cuts[n - 1] if n > 0 else None
        if heading is None and not chunk.strip():
            continue
        if lines:
            lines.append([])                       # one blank line between sections
        if heading is not None:
            level, text = heading[1], heading[2]
            headings.append(DocHeading(level, text, wikilinks.heading_slug(text), len(lines)))
        rendered = console.render_lines(_RichMd(chunk + refs, hyperlinks=True), options, pad=False)
        while rendered and not "".join(s.text for s in rendered[-1]).strip():
            rendered.pop()                         # trailing blank lines
        for segs in rendered:
            out = []
            for seg in segs:
                st = seg.style
                if st is not None and st.link:
                    idx = link_ids.setdefault(st.link, len(links))
                    if idx == len(links):
                        links.append(st.link)
                    st = st.update_link(None) + Style(underline=True) + Style.from_meta(
                        {"@click": f"screen.click_link({idx})"})
                out.append(Segment(seg.text, st, seg.control))
            lines.append(out)
    return lines, headings, links


class MarkdownDoc(ScrollView, can_focus=True):
    """A rendered Markdown document; draws only the visible lines."""

    DEFAULT_CSS = """
    MarkdownDoc {
        height: 1fr; background: #000000; overflow-x: hidden; overflow-y: scroll;
        scrollbar-size-vertical: 1;
        scrollbar-background: #000000; scrollbar-background-hover: #000000;
        scrollbar-background-active: #000000; scrollbar-color: #333333;
        scrollbar-color-hover: #555555; scrollbar-color-active: #777777;
    }
    """

    def __init__(self, source: str = "", *, id: str | None = None):
        super().__init__(id=id)
        self.source = source
        self.lines: list[list[Segment]] = []
        self.headings: list[DocHeading] = []
        self.links: list[str] = []
        self._width = 0
        self.on_scrolled = None
        self.search_query: str = ""
        self.search_matches: list[tuple[int, int, int]] = []
        self.match_index: int = -1
        self._line_matches: dict[int, list[tuple[int, int, int]]] = {}

    def update(self, source: str) -> None:
        self.source = source
        self._width = 0
        self._render_doc()

    def _render_doc(self) -> None:
        width = self.scrollable_content_region.width
        if width <= 0 or width == self._width:
            return
        self._width = width
        self.lines, self.headings, self.links = render_markdown(
            self.app.console, self.source, max(10, width - PAD - 1))
        self.virtual_size = Size(width, len(self.lines))
        self._recompute_matches()
        self.refresh()

    def _recompute_matches(self) -> None:
        self.search_matches = []
        self._line_matches = {}
        q = self.search_query
        if not q:
            self.match_index = -1
            return
        rx = re.compile(re.escape(q), re.IGNORECASE)
        for line_idx, segs in enumerate(self.lines):
            plain = "".join(s.text for s in segs)
            if not plain:
                continue
            for m in rx.finditer(plain):
                if m.end() > m.start():
                    gidx = len(self.search_matches)
                    self.search_matches.append((line_idx, m.start(), m.end()))
                    self._line_matches.setdefault(line_idx, []).append((m.start(), m.end(), gidx))
        if not self.search_matches:
            self.match_index = -1
        elif self.match_index >= len(self.search_matches):
            self.match_index = 0

    def _scroll_to_line(self, line: int) -> None:
        max_y = max(0, len(self.lines) - self.page_height)
        target = max(0, min(line - self.page_height // 3, max_y))
        self.scroll_to(y=target, animate=False, immediate=True)

    def set_search(self, query: str, *, jump: bool = True) -> int:
        self.search_query = query
        self.match_index = -1
        self._recompute_matches()
        if jump and self.search_matches:
            cur_y = round(self.scroll_offset.y)
            idx = next((i for i, (ln, _, _) in enumerate(self.search_matches) if ln >= cur_y), 0)
            self.match_index = idx
            self._scroll_to_line(self.search_matches[idx][0])
        self.refresh()
        return len(self.search_matches)

    def step_match(self, delta: int) -> tuple[int, int] | None:
        if not self.search_matches:
            return None
        if self.match_index < 0:
            self.match_index = 0 if delta >= 0 else len(self.search_matches) - 1
        else:
            self.match_index = (self.match_index + delta) % len(self.search_matches)
        self._scroll_to_line(self.search_matches[self.match_index][0])
        self.refresh()
        return self.match_index + 1, len(self.search_matches)

    def on_resize(self, event: events.Resize) -> None:
        self._render_doc()

    def watch_scroll_y(self, old: float, new: float) -> None:
        super().watch_scroll_y(old, new)
        if self.on_scrolled is not None:
            self.on_scrolled()

    @property
    def page_height(self) -> int:
        return max(1, self.scrollable_content_region.height)

    def heading_at(self, line: int) -> int | None:
        """Index of the heading whose section contains `line`."""
        found = None
        for i, h in enumerate(self.headings):
            if h.line > line:
                break
            found = i
        return found

    def render_line(self, y: int) -> Strip:
        width = self.scrollable_content_region.width or self.size.width
        base = self.rich_style
        idx = y + round(self.scroll_offset.y)
        if not 0 <= idx < len(self.lines):
            return Strip.blank(width, base)
        body = self.lines[idx]
        hits = self._line_matches.get(idx)
        if hits:
            body = _overlay_highlights(body, [(s, e, gidx == self.match_index) for s, e, gidx in hits])
        segs = [Segment(" " * PAD), *body]
        return Strip(Segment.apply_style(segs, base)).crop_extend(0, width, base)


# ---- screen ------------------------------------------------------------------------------

class MarkdownScreen(BaseScreen):
    KEYMAP = MARKDOWN_KEYS
    SCREEN_NAME = "markdown"

    DEFAULT_CSS = """
    MarkdownScreen #md-body { height: 1fr; }
    MarkdownScreen #toc {
        width: 32; display: none; background: #161616;
        border-right: solid $primary 30%;
    }
    MarkdownScreen #toc.-visible { display: block; }
    """

    def __init__(self, node_id: int, *, field_def_id: int | None = None, initial_search: str | None = None):
        super().__init__()
        self.node_id = node_id
        self.field_def_id = field_def_id
        self._initial_search = initial_search or ""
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
        self.node_id = store.resolve_entity_id("node", self.node_id)
        if self.field_def_id is not None:
            self.field_def_id = store.resolve_entity_id("field_def", self.field_def_id)
        if not store.index.is_live(self.node_id):
            return None
        node = store.get("node", self.node_id)
        if node is None:
            return None
        hint = "(/: find · n/N: next/prev · E: edit · f: links · b: backlinks · t: toc · q: back)"
        if self.field_def_id is None:
            return f"Markdown — {node['name']}   {hint}", node["notes"]
        defs = {d.id: d for d in ops.node_fields(store, self.node_id)}
        fdef = defs.get(self.field_def_id)
        if fdef is None:
            return None
        raw = ops.node_values(store, self.node_id).get(self.field_def_id) or ""
        return f"Markdown — {node['name']} · {fdef.name}   {hint}", str(raw)

    def _display_markdown(self, raw: str) -> str:
        self._raw_markdown = raw
        if not raw.strip():
            self._wiki_links = []
            return EMPTY_NOTES_MD if self.field_def_id is None else EMPTY_FIELD_MD
        rewritten, self._wiki_links = wikilinks.rewrite_for_tui(self.store, self.node_id, raw)
        return rewritten

    def compose_body(self) -> ComposeResult:
        loaded = self._load_content()
        initial = self._display_markdown(loaded[1]) if loaded is not None else ""
        with Horizontal(id="md-body"):
            toc = RowList(id="toc", empty_text="(no headings)")
            toc.can_focus = False
            yield toc
            yield MarkdownDoc(initial, id="md-viewer")

    @property
    def viewer(self) -> MarkdownDoc:
        return self.query_one("#md-viewer", MarkdownDoc)

    @property
    def toc(self) -> RowList:
        return self.query_one("#toc", RowList)

    @property
    def toc_visible(self) -> bool:
        return self.toc.has_class("-visible")

    def main_list(self) -> RowList | None:
        return None   # the document, not the TOC, takes the list keys

    def focus_main(self) -> None:
        self.viewer.focus()

    def on_mount(self) -> None:
        super().on_mount()
        loaded = self._load_content()
        if loaded is None:
            self.dismiss(None)
            return
        self.set_title(loaded[0])
        self.viewer.on_scrolled = self._sync_toc_cursor
        self.toc.on_row_clicked = self._on_toc_click
        self.focus_main()
        if self._initial_search:
            q = self._initial_search
            self._initial_search = ""
            self.call_after_refresh(self._apply_initial_search, q)

    def _apply_initial_search(self, query: str) -> None:
        self.viewer._render_doc()
        count = self.viewer.set_search(query)
        if count:
            self.flash(f"match {self.viewer.match_index + 1}/{count}: {query}")
        else:
            self.flash(f"no match: {query}", error=True)

    def do_escape(self) -> None:
        if self.viewer.search_query:
            self.viewer.set_search("")
            self.flash("")
            return
        self.dismiss(None)

    async def do_search_forward(self) -> None:
        prev_q = self.viewer.search_query
        prev_y = round(self.viewer.scroll_offset.y)

        def on_change(text: str) -> None:
            if not text:
                self.viewer.set_search("", jump=False)
                self.status.set("")
                return
            count = self.viewer.set_search(text)
            if count:
                self.flash(f"match {self.viewer.match_index + 1}/{count}: {text}")
            else:
                self.flash(f"no match: {text}", error=True)

        text = await self.ask("/", prev_q, on_change=on_change)
        if text is None:
            self.viewer.set_search(prev_q, jump=False)
            self.viewer.scroll_to(y=prev_y, animate=False, immediate=True)
            self.status.set("")
            return
        if not text:
            self.viewer.set_search("")
            self.status.set("")
            return
        count = self.viewer.set_search(text)
        if count:
            self.flash(f"match {self.viewer.match_index + 1}/{count}: {text}")
        else:
            self.flash(f"no match: {text}", error=True)

    def do_search_next(self) -> None:
        if not self.viewer.search_query:
            self.flash("no active search (press /)", error=True)
            return
        res = self.viewer.step_match(self.take_count())
        if res is None:
            self.flash(f"no match: {self.viewer.search_query}", error=True)
        else:
            self.flash(f"match {res[0]}/{res[1]}: {self.viewer.search_query}")

    def do_search_prev(self) -> None:
        if not self.viewer.search_query:
            self.flash("no active search (press /)", error=True)
            return
        res = self.viewer.step_match(-self.take_count())
        if res is None:
            self.flash(f"no match: {self.viewer.search_query}", error=True)
        else:
            self.flash(f"match {res[0]}/{res[1]}: {self.viewer.search_query}")

    def on_screen_resume(self) -> None:
        self.focus_main()

    # ---- table of contents -----------------------------------------------------

    def _refresh_toc(self) -> None:
        rows = [Text("  " * (h.level - 1) + h.text, style="bold" if h.level == 1 else "")
                for h in self.viewer.headings]
        self.toc.set_rows(rows)
        self._sync_toc_cursor()

    def _sync_toc_cursor(self) -> None:
        if not self.toc_visible:
            return
        i = self.viewer.heading_at(round(self.viewer.scroll_offset.y))
        if i is not None and i != self.toc.cursor:
            self.toc.move_cursor(i)

    def _on_toc_click(self, index: int) -> None:
        heads = self.viewer.headings
        if 0 <= index < len(heads):
            self._scroll_to_line(heads[index].line)

    def _scroll_to_line(self, line: int) -> None:
        self.viewer.scroll_to(y=line, animate=False, immediate=True)

    # ---- loading & navigation ----------------------------------------------------

    def goto_heading(self, heading: str) -> bool:
        """Scroll to a heading in the current document; flashes error if missing."""
        wanted = {wikilinks.heading_slug(heading), heading.strip().lower()}
        for h in self.viewer.headings:
            if h.slug in wanted or h.text.strip().lower() in wanted:
                self._scroll_to_line(h.line)
                return True
        self.flash(f"heading not found: #{heading}", error=True)
        return False

    def _show(self, *, scroll_top: bool = False, heading: str | None = None) -> bool:
        loaded = self._load_content()
        if loaded is None:
            self.dismiss(None)
            return False
        title, raw = loaded
        self.set_title(title)
        top = round(self.viewer.scroll_offset.y)
        self.viewer.update(self._display_markdown(raw))
        self._refresh_toc()
        if heading:
            self.goto_heading(heading)
        else:
            self._scroll_to_line(0 if scroll_top else top)
        return True

    def reload(self) -> None:
        self._show()

    async def navigate_to(
        self,
        node_id: int,
        *,
        field_def_id: int | None = None,
        heading: str | None = None,
        record: bool = True,
    ) -> None:
        """Load another node (or text field) in place inside the viewer."""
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
        self._show(scroll_top=True, heading=heading)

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

    def open_href(self, href: str) -> None:
        """Follow a link target from the rendered document (mouse click)."""
        href = href.strip()
        if not href:
            return
        if href.startswith(wikilinks.WIKI_SCHEME):
            try:
                res = self._wiki_links[int(href[len(wikilinks.WIKI_SCHEME):])]
            except (ValueError, IndexError):
                self.flash("link is no longer valid", error=True)
                return
            self.invoke(self.activate_wikilink, res)
        elif href.startswith("#"):
            self.goto_heading(href[1:])
        else:
            self.open_markdown_link(href)

    def action_click_link(self, index: int) -> None:
        links = self.viewer.links
        if 0 <= index < len(links):
            self.open_href(links[index])

    def open_markdown_link(self, href: str) -> None:
        from urllib.parse import urlsplit

        scheme = urlsplit(href.strip()).scheme.lower()
        if scheme in ("http", "https", "mailto", "ftp"):
            self.tapp.open_url(href.strip())
            self.flash(f"opening {href.strip()}")
        else:
            self.flash(f"unsupported link: {href}", error=True)

    # ---- scrolling (vim keys) -----------------------------------------------------

    def _scroll_by(self, lines: int) -> None:
        self.viewer.scroll_relative(y=lines, animate=False, immediate=True)

    def do_cursor_down(self) -> None:
        self._scroll_by(1)

    def do_cursor_up(self) -> None:
        self._scroll_by(-1)

    def do_half_page_down(self) -> None:
        self._scroll_by(max(1, self.viewer.page_height // 2))

    def do_half_page_up(self) -> None:
        self._scroll_by(-max(1, self.viewer.page_height // 2))

    def do_page_down(self) -> None:
        self._scroll_by(max(1, self.viewer.page_height - 2))

    def do_page_up(self) -> None:
        self._scroll_by(-max(1, self.viewer.page_height - 2))

    def do_top(self) -> None:
        self.viewer.scroll_home(animate=False, immediate=True)

    def do_bottom(self) -> None:
        self.viewer.scroll_end(animate=False, immediate=True)

    # ---- actions ------------------------------------------------------------------

    def do_toggle_toc(self) -> None:
        self.toc.toggle_class("-visible")
        if self.toc_visible:
            self._refresh_toc()
        self.flash("table of contents shown" if self.toc_visible else "table of contents hidden")

    async def do_jump_heading(self) -> None:
        heads = self.viewer.headings
        if not heads:
            self.flash("no headings in this document")
            return
        items = [PickItem(h.line, h.text, "  " * (h.level - 1) + h.text) for h in heads]
        line = await self.app.push_screen_wait(PickerScreen("Jump to heading", items, allow_fuzzy=False))
        if line is not None:
            self._scroll_to_line(line)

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
            self._show()

    def do_undo(self) -> None:
        label = self.store.undo()
        self.flash(f"undid: {label}" if label else "nothing to undo")
        self.reload()

    def do_redo(self) -> None:
        label = self.store.redo()
        self.flash(f"redid: {label}" if label else "nothing to redo")
        self.reload()
