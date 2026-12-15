"""The main node tree screen (SPEC §7, §8, §9, §11, §14)."""

import shlex

from textual.app import ComposeResult

from treenode import clipboard
from treenode.core import check as checkmod
from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.query import QueryError, build_grep_query, run_query, strip_query_prefix
from treenode.core.tags import normalize_tag
from treenode.db.connection import backup
from treenode.errors import NotFoundError, TreenodeError, ValidationError
from treenode.io import FORMATS, export_file, export_text, import_file, import_text
from treenode.ui.base import BaseScreen
from treenode.ui.selection import OrderedIdSet
from treenode.ui.keymap import TREE_KEYS, Match
from treenode.ui.screens.node_link import LinkNode, NodeLinkScreen
from treenode.ui.screens.picker import CommandPalette, PickerScreen, PickItem, node_items
from treenode.ui.sources import NodeSource
from treenode.ui.widgets import TreeView

_INCOMPLETE_QUERY = "completed=false"


def _plural(n: int, w: str) -> str:
    return f"{n} {w}" if n == 1 else f"{n} {w}s"


class TreeScreen(BaseScreen):
    KEYMAP = TREE_KEYS
    SCREEN_NAME = "tree"

    def __init__(self) -> None:
        super().__init__()
        self.visual_anchor: int | None = None
        self.visual_base = OrderedIdSet()
        self._last_edit: tuple[str, dict[str, object]] | None = None
        self._replaying = False

    def _record_edit(self, kind: str, **data: object) -> None:
        if not self._replaying:
            self._last_edit = (kind, data)

    def lookup_key(self, pending: list[str]) -> Match | str | None:
        if self.visual_anchor is not None and pending in (["d"], ["y"]):
            m = self.keymap.lookup(pending)
            if isinstance(m, Match):
                return m
            if pending == ["d"] and self.keymap.lookup(["d", "d"]) == Match("delete"):
                return Match("delete")
            if pending == ["y"] and self.keymap.lookup(["y", "y"]) == Match("yank"):
                return Match("yank")
        return super().lookup_key(pending)

    def compose_body(self) -> ComposeResult:
        yield TreeView(NodeSource(self.store, self.tapp.config), id="tree",
                       empty_text="(empty — press o to add a node)")

    @property
    def tree(self) -> TreeView:
        return self.query_one("#tree", TreeView)

    @property
    def node_source(self) -> NodeSource:
        assert isinstance(self.tree.source, NodeSource)
        return self.tree.source

    def on_mount(self) -> None:
        super().on_mount()
        tree = self.tree
        tree.indent = int(self.tapp.config["tree"].get("indent", 2) or 2)
        tree.on_cursor_moved = self._cursor_moved
        self.refresh_tree()
        tree.focus()

    def on_screen_resume(self) -> None:
        self.refresh_tree()
        self.tree.focus()

    def on_external_change(self) -> None:
        self.visual_anchor = None
        self.refresh_tree()
        if not self.prompting:
            self.flash("updated with changes from another session")

    # ---- helpers ---------------------------------------------------------------

    def _remap_node_refs(self, tree: TreeView, keep: int | None) -> int | None:
        app = self.tapp
        register_ids = app.register[1] if app.register else []
        refs = [*app.selection, *app.jumps, *register_ids, *self.visual_base]
        refs.extend(i for i in (tree.root, keep, self.visual_anchor) if i is not None)
        remapped = self.store.remapped_node_ids(refs)
        if not remapped:
            return keep
        app.selection = OrderedIdSet(remapped.get(i, i) for i in app.selection)
        app.jumps = [remapped.get(i, i) for i in app.jumps]
        if app.register:
            app.register = (app.register[0], [remapped.get(i, i) for i in register_ids])
        if tree.root is not None:
            tree.root = remapped.get(tree.root, tree.root)
        if self.visual_anchor is not None:
            self.visual_anchor = remapped.get(self.visual_anchor, self.visual_anchor)
            self.visual_base = OrderedIdSet(remapped.get(i, i) for i in self.visual_base)
        return remapped.get(keep, keep) if keep is not None else None

    def refresh_tree(self, keep: int | None = None) -> None:
        app = self.tapp
        idx = self.store.index
        tree = self.tree
        if self.store.is_replica:
            keep = self._remap_node_refs(tree, tree.cursor_id if keep is None else keep)
        app.selection.intersection_update({i for i in app.selection if idx.is_live(i)})
        if tree.root is not None and not idx.is_live(tree.root):
            tree.root = None
        src = self.node_source
        if src.filter_active:
            src.recompute_filter(tree.root)
            tree.empty_text = f"(no nodes match filter: {src.filter_query} — press Esc or :filter to clear)"
        else:
            tree.empty_text = "(empty — press o to add a node)"
        tree.marked = app.selection
        tree.rebuild(keep)
        self._update_title()
        self.update_info()

    def _update_title(self) -> None:
        root = self.tree.root
        name = self.store.path.name if self.store.path else "treenode"
        base = f"treenode — {name}" if root is None else f"⌂ {self.store.index.path(root, ' / ')}"
        src = self.node_source
        if src.filter_active:
            suffix = " · sorted" if src.filter_sorted else ""
            base += f"   [filter: {src.filter_query} — {len(src.filter_ids)} match(es){suffix}]"
        self.set_title(base)

    def apply_tree_filter(self, query: str) -> int:
        """Apply (or clear if blank) a live hierarchical v2 tree filter."""
        src = self.node_source
        q = strip_query_prefix(query)
        if not q:
            self.clear_tree_filter()
            return 0
        count = src.set_filter(q, root=self.tree.root)
        self.visual_anchor = None
        self.refresh_tree(keep=src.filter_ids[0] if src.filter_ids else None)
        self.flash(f"filter: {_plural(count, 'match')} (Esc or :filter to clear)")
        return count

    def clear_tree_filter(self) -> None:
        src = self.node_source
        if not src.filter_active:
            return
        keep = self.cursor
        src.clear_filter()
        self.visual_anchor = None
        self.refresh_tree(keep=keep)
        self.flash("cleared tree filter")

    def info_text(self) -> str:
        parts = []
        if self.visual_anchor is not None:
            parts.append("-- VISUAL --")
        reg = self.tapp.register
        if reg:
            parts.append(f"{reg[0]}: {len(reg[1])}")
        return "  ".join([*parts, super().info_text()])

    @property
    def cursor(self) -> int | None:
        return self.tree.cursor_id

    def targets(self) -> list[int]:
        """Selection (tree order) if any, else the cursor node."""
        sel = self.tapp.selection
        idx = self.store.index
        if sel:
            return sorted((i for i in sel if idx.is_live(i)), key=idx.order_key)
        return [self.cursor] if self.cursor is not None else []

    def require_cursor(self) -> int:
        if self.cursor is None:
            raise ValidationError("no node here — press o to add one")
        return self.cursor

    def goto(self, node_id: int, record: bool = True) -> bool:
        idx = self.store.index
        if not idx.is_live(node_id):
            if node_id in idx and idx.is_in_inactive_branch(node_id):
                from treenode.core import versioning as _V
                bname = _V.inactive_branch_label(self.store, node_id) or "inactive"
                self.flash(f"node is in inactive branch {bname!r}", error=True)
            else:
                self.flash("node is not in the tree", error=True)
            return False
        tree = self.tree
        src = self.node_source
        if src.filter_active and node_id not in src.filter_matches and node_id not in src.filter_ancestors:
            src.clear_filter()
            self._update_title()
        if tree.root is not None and tree.root != node_id and tree.root not in idx.ancestors(node_id):
            tree.root = None
            self._update_title()
        if record and self.cursor is not None and self.cursor != node_id:
            self.tapp.record_jump(self.cursor)
        if not tree.reveal(node_id):
            tree.rebuild(keep=node_id)
        return True

    def _cursor_moved(self) -> None:
        if self.visual_anchor is not None:
            tree = self.tree
            lo, hi = sorted((self.visual_anchor, tree.cursor))
            rng = {tree.items[i][0] for i in range(lo, min(hi, len(tree.items) - 1) + 1)}
            sel = self.tapp.selection
            sel.clear()
            sel.update(self.visual_base | rng)
            tree.refresh()
            self.update_info()

    def after_change(self, keep: int | None = None, message: str | None = None) -> None:
        self.visual_anchor = None
        self.refresh_tree(keep)
        if message:
            self.flash(message)

    # ---- navigation ---------------------------------------------------------------

    def do_collapse_or_parent(self) -> None:
        tree, cid = self.tree, self.cursor
        if cid is None:
            return
        if not self.node_source.filter_active and cid in tree.expanded and self.node_source.has_children(cid):
            tree.set_expanded(cid, False)
            return
        self.do_go_parent()

    def do_go_parent(self) -> None:
        """h: the parent row, collapsing nothing (stops at the hoisted node)."""
        tree = self.tree
        for _ in range(self.take_count()):
            cid = self.cursor
            if cid is None:
                return
            parent = self.store.index.get(cid).parent_id
            if parent is None or parent == tree.root:
                return
            i = tree.index_of(parent)
            if i is None:
                return
            tree.move_cursor(i)

    def _visible_siblings(self) -> tuple[list[int], int]:
        cid = self.cursor
        if cid is None:
            return [], -1
        idx = self.store.index
        par = idx.get(cid).parent_id
        sibs = [i for i, (nid, _) in enumerate(self.tree.items) if idx.get(nid).parent_id == par]
        try:
            pos = sibs.index(self.tree.cursor)
        except ValueError:
            return [], -1
        return sibs, pos

    def do_prev_sibling(self) -> None:
        sibs, pos = self._visible_siblings()
        if sibs:
            self.tree.move_cursor(sibs[max(0, pos - self.take_count())])

    def do_next_sibling(self) -> None:
        sibs, pos = self._visible_siblings()
        if sibs:
            self.tree.move_cursor(sibs[min(len(sibs) - 1, pos + self.take_count())])

    def do_first_sibling(self) -> None:
        sibs, _ = self._visible_siblings()
        if sibs:
            self.tree.move_cursor(sibs[0])

    def do_last_sibling(self) -> None:
        sibs, _ = self._visible_siblings()
        if sibs:
            self.tree.move_cursor(sibs[-1])

    def do_expand_or_child(self) -> None:
        tree, cid = self.tree, self.cursor
        if cid is None or not self.node_source.has_children(cid):
            return
        if cid not in tree.expanded:
            tree.set_expanded(cid, True)
        else:
            tree.move_by(1)

    def _search(self, text: str, backwards: bool, include_current: bool) -> int | None:
        return self.store.index.find(text, self.cursor, backwards=backwards,
                                     include_start=include_current, root=self.tree.root)

    async def do_search_forward(self, backwards: bool = False) -> None:
        start = self.cursor
        tree = self.tree

        def on_change(text: str) -> None:
            if start is not None and tree.cursor_id != start and self.store.index.is_live(start):
                tree.reveal(start)
            if not text:
                return
            m = self._search(text, backwards, include_current=True)
            if m is None:
                self.flash(f"no match: {text}", error=True)
            else:
                self.status.set("")
                tree.reveal(m)

        text = await self.ask("?" if backwards else "/", on_change=on_change)
        if not text:
            if start is not None and self.store.index.is_live(start):
                tree.reveal(start)
            return
        self.tapp.last_search = (text, backwards)
        if self.cursor is not None and start is not None and self.cursor != start:
            self.tapp.record_jump(start)
        elif self._search(text, backwards, include_current=True) is None:
            self.flash(f"no match: {text}", error=True)

    async def do_search_backward(self) -> None:
        await self.do_search_forward(backwards=True)

    def _repeat_search(self, reverse: bool) -> None:
        last = self.tapp.last_search
        if last is None:
            self.flash("no previous search", error=True)
            return
        text, backwards = last
        m = self._search(text, backwards != reverse, include_current=False)
        if m is None:
            self.flash(f"no match: {text}", error=True)
        else:
            self.goto(m)

    def do_search_next(self) -> None:
        for _ in range(self.take_count()):
            self._repeat_search(False)

    def do_search_prev(self) -> None:
        for _ in range(self.take_count()):
            self._repeat_search(True)

    async def do_fuzzy_find(self) -> None:
        items = node_items(self.store, root=self.tree.root)
        nid = await self.app.push_screen_wait(
            PickerScreen("Find node", items, fuzzy=True))
        if nid is not None:
            self.goto(nid)

    async def do_grep(self) -> None:
        text = await self.ask("Full-text search:", query=True)
        if not text or not text.strip():
            return
        q = build_grep_query(text)
        if not q:
            return
        ids = run_query(self.store, q, root=self.tree.root)
        from treenode.ui.screens.lists import SearchResultsScreen
        self.app.push_screen(SearchResultsScreen(q, ids, title="Grep", root=self.tree.root))

    async def do_tree_filter(self) -> None:
        src = self.node_source
        prev_query = src.filter_query

        def on_change(text: str) -> None:
            q = strip_query_prefix(text)
            if not q:
                src.clear_filter()
                self.refresh_tree()
                self.status.set("")
                return
            try:
                count = src.set_filter(q, root=self.tree.root)
                self.refresh_tree(keep=src.filter_ids[0] if src.filter_ids else None)
                self.status.set(f"{_plural(count, 'match')}")
            except QueryError as e:
                self.status.set(str(e), error=True)

        v = await self.ask("Filter tree (blank to clear):", prev_query, on_change=on_change, query=True)
        if v is None:
            # Cancelled: restore previous filter
            if prev_query:
                src.set_filter(prev_query, root=self.tree.root)
            else:
                src.clear_filter()
            self.refresh_tree()
            self.status.set("")
            return
        self.apply_tree_filter(v)

    def do_toggle_incomplete_filter(self) -> None:
        if self.node_source.filter_query == _INCOMPLETE_QUERY:
            self.clear_tree_filter()
        else:
            self.apply_tree_filter(_INCOMPLETE_QUERY)

    def do_search_incomplete(self) -> None:
        self.show_results(_INCOMPLETE_QUERY, title="Incomplete items")

    def do_jump_back(self) -> None:
        for _ in range(self.take_count()):
            nid = self.tapp.jump_back(self.cursor)
            if nid is None:
                break
            self.goto(nid, record=False)

    def do_jump_forward(self) -> None:
        for _ in range(self.take_count()):
            nid = self.tapp.jump_forward()
            if nid is None:
                break
            self.goto(nid, record=False)

    def do_hoist(self) -> None:
        cid = self.require_cursor()
        if not self.store.index.has_children(cid):
            raise ValidationError("node has no children to hoist into")
        self.visual_anchor = None  # row indices change with the root
        self.tree.root = cid
        self.refresh_tree()
        self.tree.move_cursor(0)

    def do_unhoist(self) -> None:
        root = self.tree.root
        if root is None:
            self.flash("not hoisted")
            return
        self.visual_anchor = None
        self.tree.root = self.store.index.get(root).parent_id
        self.refresh_tree(keep=root)

    def do_set_mark(self, letter: str) -> None:
        ops.set_bookmark(self.store, self.require_cursor(), letter=letter)
        self.flash(f"mark '{letter}' set")

    def do_jump_mark(self, letter: str) -> None:
        r = self.store.read_one("SELECT node_id FROM bookmark WHERE letter = ?", (letter,))
        if r is None:
            raise NotFoundError(f"mark '{letter}' not set")
        self.goto(r["node_id"])

    # ---- folding ---------------------------------------------------------------------

    def do_fold_toggle(self) -> None:
        cid = self.cursor
        if cid is not None:
            self.tree.set_expanded(cid, cid not in self.tree.expanded)

    def do_fold_open(self) -> None:
        if self.cursor is not None:
            self.tree.set_expanded(self.cursor, True)

    def do_fold_close(self) -> None:
        if self.cursor is not None:
            self.tree.set_expanded(self.cursor, False)

    def _fold_all(self, expanded: bool, root: int | None) -> None:
        idx = self.store.index
        ids = [i for i in idx.walk(root, include_root=root is not None) if idx.has_children(i)]
        self.node_source.set_expanded_many(ids, expanded)
        self.refresh_tree()

    def do_fold_open_subtree(self) -> None:
        if self.cursor is not None:
            self._fold_all(True, self.cursor)

    def do_fold_close_subtree(self) -> None:
        if self.cursor is not None:
            keep = self.cursor
            self._fold_all(False, keep)
            i = self.tree.index_of(keep)
            if i is not None:
                self.tree.move_cursor(i)

    def do_fold_open_all(self) -> None:
        self._fold_all(True, self.tree.root)

    def do_fold_close_all(self) -> None:
        keep = self.cursor
        self._fold_all(False, self.tree.root)
        # keep cursor on the top-level ancestor of the old cursor
        if keep is not None and self.store.index.is_live(keep):
            anc = [keep, *self.store.index.ancestors(keep)]
            for a in anc:
                if self.tree.index_of(a) is not None:
                    self.tree.move_cursor(self.tree.index_of(a))  # type: ignore[arg-type]
                    break

    # ---- creating & editing ---------------------------------------------------------

    def _create_at(self, where: str, name: str, type_id: int | None = None) -> int:
        tree, cid = self.tree, self.cursor
        if cid is None:
            parent, pos = tree.root, None
        elif where == "child":
            parent, pos = cid, None
        else:
            e = self.store.index.get(cid)
            parent = e.parent_id
            pos = e.position + (1 if where == "below" else 0)
        nid = ops.create_node(self.store, name, parent, pos, type_id=type_id)
        if where == "child" and cid is not None:
            ops.set_expanded(self.store, cid, True)
        self.visual_anchor = None
        self.refresh_tree()
        self.goto(nid, record=False)
        return nid

    async def _add(self, where: str) -> None:
        cid = self.cursor
        label = {"below": "New sibling:", "above": "New sibling above:", "child": "New child:"}[where]
        if cid is None:
            label = "New node:"
        name = await self.ask(label)
        if not name or not name.strip():
            self.flash("cancelled")
            return
        self._create_at(where, name)
        self._record_edit("add", where=where, name=name)

    async def do_add_sibling_below(self) -> None:
        await self._add("below")

    async def do_add_sibling_above(self) -> None:
        await self._add("above")

    async def do_add_child(self) -> None:
        await self._add("child")

    async def do_add_child_typed(self) -> None:
        tid = await self.pick_type("Type for new child")
        if tid is None:
            return
        name = await self.ask(f"New {T.get_type(self.store, tid).name}:")
        if not name or not name.strip():
            self.flash("cancelled")
            return
        self._create_at("child", name, type_id=tid)
        self._record_edit("add", where="child", name=name, type_id=tid)

    def do_fill_series(self) -> None:
        from treenode.core.series import MAX_FILL, series_names

        ids = self.targets() or [self.require_cursor()]
        count = self.take_count()
        if count > 1:
            src = [self.store.index.get(i).name for i in ids]
            names = series_names(src, 1, min(count, MAX_FILL))
            if not names:
                raise ValidationError(f"no series pattern in {src[-1]!r}")
            new = ops.fill_series(self.store, ids, names)
            self._record_edit("fill_series")
            first = self.store.index.get(new[0]).name
            last = self.store.index.get(new[-1]).name
            self.after_change(new[-1], f"added {len(new)} nodes: {first!r} … {last!r}")
            return
        (nid,) = ops.fill_series(self.store, ids)
        self._record_edit("fill_series")
        self.after_change(nid, f"added {self.store.index.get(nid).name!r}")

    async def do_fill_series_preview(self) -> None:
        from treenode.core.series import plan_series
        from treenode.ui.screens.fill import FillScreen

        ids = self.targets() or [self.require_cursor()]
        names = [self.store.index.get(i).name for i in ids]
        if plan_series(names) is None:
            raise ValidationError(f"no series pattern in {names[-1]!r}")
        carry_move_items = ops.carry_uncompleted_preview(self.store, ids[-1], mode="move")
        carry_copy_items = ops.carry_uncompleted_preview(self.store, ids[-1], mode="copy")
        res = await self.app.push_screen_wait(
            FillScreen(
                names,
                carry_move_items=carry_move_items,
                carry_copy_items=carry_copy_items,
            )
        )
        if not res:
            return
        chosen, carry_mode = res
        new = ops.fill_series(
            self.store,
            ids,
            chosen,
            carry_uncompleted=(carry_mode is not None),
            carry_mode=(carry_mode or "copy"),
        )
        first = self.store.index.get(new[0]).name
        msg = f"added {first!r}" if len(new) == 1 else \
            f"added {len(new)} nodes: {first!r} … {self.store.index.get(new[-1]).name!r}"
        if carry_mode == "move" and carry_move_items:
            msg += f" (moved {len(carry_move_items)})"
        elif carry_mode == "copy" and carry_copy_items:
            msg += f" (copied {len(carry_copy_items)})"
        self.after_change(new[-1], msg)

    async def do_rename(self) -> None:
        cid = self.require_cursor()
        old = self.store.index.get(cid).name
        name = await self.ask("Rename:", old)
        if name is None or name == old:
            return
        ops.rename_node(self.store, cid, name)
        self.after_change(cid)

    def do_details(self) -> None:
        from treenode.ui.screens.details import DetailsScreen
        self.app.push_screen(DetailsScreen(self.require_cursor()))

    async def do_follow_node_link(self) -> None:
        source = self.require_cursor()
        with self.store.read_snapshot():
            values = ops.node_values(self.store, source)
            links = [
                (field.name, values[field.id]) for field in ops.node_fields(self.store, source)
                if field.kind is F.Kind.NODE_LINK and field.id in values
            ]
        if not links:
            raise ValidationError("no link fields with a value on this node")

        if len(links) == 1:
            _, target = links[0]
        else:
            idx = self.store.index
            items = [
                PickItem(target, name, path=idx.path(target, " / ") if idx.is_live(target)
                         else f"#{target} (unavailable)")
                for name, target in links
            ]
            target = await self.app.push_screen_wait(PickerScreen("Follow node link", items))
            if target is None:
                return

        if self.store.sync():
            self.refresh_tree()
        target, = self.store.resolve_node_ids([target])
        self.goto(target)

    async def do_toggle_checkbox(self) -> None:
        cid = self.require_cursor()
        boxes = ops.checkbox_states(self.store, cid)
        if not boxes:
            self.flash("no checkbox fields on this node")
            return

        if len(boxes) == 1:
            field, _ = boxes[0]
        else:
            items = [PickItem(field, field.name, note=F.checkbox_label(st))
                     for field, st in boxes]
            picker = PickerScreen("Toggle checkbox", items, allow_fuzzy=False)
            field = await self.app.push_screen_wait(picker)
            if field is None:
                return

        new_state = ops.toggle_checkbox(self.store, [cid], field.name, def_id=field.id)
        self._record_edit("toggle_checkbox", name=field.name)
        self.after_change(cid, f"{field.name}: {F.checkbox_label(new_state)}")

    def do_view_notes(self) -> None:
        from treenode.ui.screens.markdown import MarkdownScreen
        cid = self.require_cursor()
        self.app.push_screen(MarkdownScreen(cid))

    async def do_spreadsheet(self) -> None:
        from treenode.ui.screens.spreadsheet import SpreadsheetScreen
        cid = self.require_cursor()
        sheets = ops.spreadsheet_fields(self.store, cid)
        if not sheets:
            if self.store.readonly:
                self.flash("no spreadsheet fields on this node")
                return
            if not await self.confirm("No spreadsheet field on this node — add a 'Sheet' field?"):
                return
            taken = {d.name.casefold() for d in ops.node_fields(self.store, cid)}
            name = "Sheet"
            n = 2
            while name.casefold() in taken:
                name = f"Sheet {n}"
                n += 1
            did = ops.add_field_def(self.store, "node", cid, name, "spreadsheet")
            self.app.push_screen(SpreadsheetScreen(cid, did))
            return
        if len(sheets) == 1:
            field = sheets[0]
        else:
            vals = ops.node_values(self.store, cid)
            items = [
                PickItem(
                    d,
                    d.name,
                    note=vals[d.id].summary() if d.id in vals else "empty sheet",
                )
                for d in sheets
            ]
            field = await self.app.push_screen_wait(
                PickerScreen("Open spreadsheet", items, allow_fuzzy=False)
            )
            if field is None:
                return
        self.app.push_screen(SpreadsheetScreen(cid, field.id))

    async def do_edit_notes(self) -> None:
        cid = self.require_cursor()
        row = self.store.get("node", cid)
        if row is None:
            raise NotFoundError("node not found")
        new = await self.tapp.edit_text(row["notes"])
        if new is not None and new != row["notes"]:
            ops.set_notes(self.store, cid, new)
            self.after_change(cid, "notes saved")

    async def do_edit_in_editor(self) -> None:
        from treenode.ui.screens.details import edit_node_in_editor
        cid = self.require_cursor()
        if await edit_node_in_editor(self, cid):
            self.after_change(cid)

    async def do_edit_subtree_notes(self) -> None:
        from treenode.ui.screens.details import edit_subtree_in_editor
        cid = self.require_cursor()
        if await edit_subtree_in_editor(self, cid):
            self.after_change(cid)

    async def pick_type(self, title: str = "Choose type") -> int | None:
        items = []
        for t in T.all_types(self.store):
            chain = " / ".join(x.name for x in T.type_chain(self.store, t.id))
            items.append(PickItem(t.id, t.name, chain))
        items.sort(key=lambda i: i.path.casefold())
        return await self.app.push_screen_wait(PickerScreen(title, items))

    async def do_change_type(self) -> None:
        targets = self.targets()
        if not targets:
            raise ValidationError("nothing to change")
        tid = await self.pick_type(f"Type for {_plural(len(targets), 'node')}")
        if tid is not None:
            ops.change_node_type(self.store, targets, tid)
            self._record_edit("change_type", type_id=tid)
            self.after_change(message=f"type set to {T.get_type(self.store, tid).name}")

    def all_tag_names(self) -> list[str]:
        return ["#" + r["tag"] for r in self.store.read("SELECT DISTINCT tag FROM node_tag ORDER BY tag")]

    async def do_edit_tags(self) -> None:
        targets = self.targets()
        if not targets:
            raise ValidationError("nothing to tag")
        if len(targets) == 1:
            nid = targets[0]
            have = [r["tag"] for r in self.store.read(
                "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual' ORDER BY tag", (nid,))]
            default = " ".join("#" + t for t in have)
            text = await self.ask("Manual tags:", default + (" " if default else ""),
                                  suggestions=self.all_tag_names())
            if text is None:
                return
            want = [normalize_tag(t) for t in text.split()]
            add = [t for t in want if t not in have]
            rem = [t for t in have if t not in want]
            with self.store.action("Edit tags"):
                ops.remove_manual_tags(self.store, [nid], rem)
                ops.add_manual_tags(self.store, [nid], add)
            if add or rem:
                self._record_edit("tags", add=add, rem=rem)
        else:
            text = await self.ask(f"Tags for {len(targets)} nodes (+tag adds, -tag removes):",
                                  suggestions=self.all_tag_names())
            if not text:
                return
            add, rem = [], []
            for tok in text.split():
                if tok.startswith("-"):
                    rem.append(normalize_tag(tok[1:]))
                else:
                    add.append(normalize_tag(tok.lstrip("+")))
            with self.store.action("Edit tags"):
                if add:
                    ops.add_manual_tags(self.store, targets, add)
                if rem:
                    ops.remove_manual_tags(self.store, targets, rem)
            if add or rem:
                self._record_edit("tags", add=add, rem=rem)
        self.after_change(message="tags updated")

    # ---- selection --------------------------------------------------------------------

    def do_toggle_select(self) -> None:
        cid = self.cursor
        if cid is None:
            return
        sel = self.tapp.selection
        sel.symmetric_difference_update({cid})
        self.tree.refresh()
        self.tree.move_by(1)
        self.update_info()

    def do_visual(self) -> None:
        if self.visual_anchor is not None:
            self.visual_anchor = None
            self.flash("")
        elif self.cursor is not None:
            self.visual_anchor = self.tree.cursor
            self.visual_base = OrderedIdSet(self.tapp.selection)
            self._cursor_moved()
        self.update_info()

    def do_select_subtree(self) -> None:
        cid = self.require_cursor()
        self.tapp.selection.update([cid, *self.store.index.walk(cid)])
        self.tree.refresh()
        self.update_info()

    def do_select_all(self) -> None:
        self.tapp.selection.update(i for i, _ in self.tree.items)
        self.tree.refresh()
        self.update_info()

    def do_invert_selection(self) -> None:
        sel = self.tapp.selection
        sel.symmetric_difference_update({i for i, _ in self.tree.items})
        self.tree.refresh()
        self.update_info()

    def do_escape(self) -> None:
        if self.visual_anchor is not None:
            self.visual_anchor = None
        elif self.tapp.selection:
            self.tapp.selection.clear()
            self.tree.refresh()
        elif self.node_source.filter_active:
            self.clear_tree_filter()
            return
        self.status.set("")
        self.update_info()

    # ---- delete / move / clone ----------------------------------------------------------

    def do_delete(self) -> None:
        targets = self.targets()
        if not targets:
            return
        roots = self.store.index.topmost(targets)
        n = len(roots) + sum(len(self.store.index.descendants(r)) for r in roots)
        # cursor goes to the next visible row not being deleted
        tree = self.tree
        doomed = set(roots)
        for r in roots:
            doomed.update(self.store.index.descendants(r))
        keep = None
        for i in list(range(tree.cursor + 1, len(tree.items))) + list(range(tree.cursor - 1, -1, -1)):
            if tree.items[i][0] not in doomed:
                keep = tree.items[i][0]
                break
        ops.trash_nodes(self.store, roots)
        self.tapp.register = ("deleted", roots)
        self.visual_anchor = None
        self.tapp.selection.clear()
        self._record_edit("delete")
        self.after_change(keep, f"deleted {_plural(n, 'node')} to trash (p/P to paste, u to undo)")

    def do_cut(self) -> None:
        targets = self.targets()
        if targets:
            self.tapp.register = ("cut", self.store.index.topmost(targets))
            self.visual_anchor = None
            self.flash(f"cut {_plural(len(self.tapp.register[1]), 'node')} — p/P to move here")
            self.update_info()

    def do_yank(self) -> None:
        targets = self.targets()
        if not targets:
            return
        roots = self.store.index.topmost(targets)
        self.tapp.register = ("yank", roots)
        text = export_text(self.store, "txt", roots)
        self.tapp.copy_to_system(text)
        self.visual_anchor = None
        self.flash(f"yanked {_plural(len(roots), 'subtree')} (copied as text) — p/P to clone")
        self.update_info()

    def _paste(self, where: str) -> None:
        reg = self.tapp.register
        if not reg:
            raise ValidationError("nothing cut or yanked")
        kind, ids = reg
        if kind == "deleted":
            ids = [
                i for i in ids
                if (r := self.store.get("node", i)) is not None
                and r["deleted_at"] is not None and r["branch_id"] is None
            ]
            if not ids:
                self.tapp.register = None
                raise ValidationError("the deleted nodes are no longer in trash")
        else:
            ids = [i for i in ids if self.store.index.is_live(i)]
            if not ids:
                self.tapp.register = None
                raise ValidationError("the cut/yanked nodes no longer exist")
        cid = self.cursor
        if cid is None:
            parent, pos = self.tree.root, None
        elif where == "child":
            parent, pos = cid, None
        else:
            e = self.store.index.get(cid)
            parent = e.parent_id
            pos = e.position + (1 if where == "below" else 0)
        if kind == "deleted":
            restored = ops.restore_nodes_to(self.store, ids, parent, pos)
            self.tapp.register = None
            first, msg = restored[0], f"pasted {_plural(len(restored), 'node')} from trash"
        elif kind == "cut":
            moved = ops.move_nodes(self.store, ids, parent, pos)
            self.tapp.register = None
            first, msg = moved[0], f"moved {_plural(len(moved), 'node')}"
        else:
            new = ops.clone_nodes(self.store, ids, parent, pos)
            first, msg = new[0], f"cloned {_plural(len(new), 'subtree')}"
        if where == "child" and cid is not None:
            ops.set_expanded(self.store, cid, True)
        self.tapp.selection.clear()
        self._record_edit("paste", where=where)
        self.after_change(first, msg)
        self.goto(first, record=False)

    def do_paste_sibling(self) -> None:
        self._paste("below")

    def do_paste_sibling_above(self) -> None:
        self._paste("above")

    def do_paste_child(self) -> None:
        self._paste("child")

    def _paste_clipboard(self, where: str) -> None:
        text = clipboard.paste()
        if not text.strip():
            raise ValidationError("clipboard is empty")
        cid = self.cursor
        if cid is None:
            new = import_text(self.store, "txt", text, self.tree.root)
            if self.tree.root is not None:
                ops.set_expanded(self.store, self.tree.root, True)
        elif where == "child":
            new = import_text(self.store, "txt", text, cid)
            ops.set_expanded(self.store, cid, True)
        else:
            new = import_text(self.store, "txt", text, where=where, target_id=cid)
        if not new:
            raise ValidationError("clipboard has no items to paste")
        self.after_change(new[0], f"pasted {_plural(len(new), 'top-level node')}")
        self.goto(new[0], record=False)

    def do_paste_clipboard(self) -> None:
        self._paste_clipboard("child")

    def do_paste_clipboard_sibling(self) -> None:
        self._paste_clipboard("below")

    def do_paste_clipboard_sibling_above(self) -> None:
        self._paste_clipboard("above")

    async def do_move_to(self) -> None:
        targets = self.targets()
        if not targets:
            return
        idx = self.store.index
        pair = [i for i in self.tapp.selection if idx.is_live(i)]
        if len(pair) == 2 and not await self._move_pair(*pair):
            return
        roots = self.store.index.topmost(targets)
        exclude = set(roots)
        for r in roots:
            exclude.update(self.store.index.descendants(r))
        items = [PickItem(-1, "(top level)", "")] + node_items(self.store, exclude)
        dest = await self.app.push_screen_wait(
            PickerScreen(f"Move {_plural(len(roots), 'node')} to…", items))
        if dest is None:
            return
        parent = None if dest == -1 else dest
        ops.move_nodes(self.store, roots, parent)
        if parent is not None:
            ops.set_expanded(self.store, parent, True)
        self.visual_anchor = None
        self.tapp.selection.clear()
        self.after_change(roots[0], f"moved {_plural(len(roots), 'node')}")

    async def _move_pair(self, src: int, dst: int) -> bool:
        """`M` with two selected: move the first selected (src) into the
        other as its last child; `s`/tab swaps them, `p` falls back to the
        picker for both. Returns True to fall back to the picker."""
        idx = self.store.index
        while True:
            if not idx.is_live(src) or not idx.is_live(dst):
                raise NotFoundError("selected node is no longer in the tree")
            blocked = src == dst or src in idx.ancestors(dst)
            what = f"Move {idx.get(src).name} ⇄ into {idx.get(dst).name}"
            if blocked:
                what += f"  (can't: {idx.get(dst).name} is inside it; swap)"
            key = await self.choose_key(
                f"{what}   s swap · enter move · p pick a destination for both · esc cancel")
            if key in ("s", "tab"):
                src, dst = dst, src
            elif key == "enter":
                if not idx.is_live(src) or not idx.is_live(dst):
                    raise NotFoundError("selected node is no longer in the tree")
                if src == dst or src in idx.ancestors(dst):
                    continue
                ops.move_nodes(self.store, [src], dst)
                ops.set_expanded(self.store, dst, True)
                self.visual_anchor = None
                self.tapp.selection.clear()
                self.after_change(src, f"moved {idx.get(src).name!r} into {idx.get(dst).name!r}")
                return False
            elif key == "p":
                return True
            else:
                self.flash("move cancelled")
                return False

    def do_move_down(self) -> None:
        self._shift(1)

    def do_move_up(self) -> None:
        self._shift(-1)

    def _shift(self, delta: int) -> None:
        targets = self.targets()
        if not targets:
            return
        keep = self.cursor
        self.visual_anchor = None
        moved = False
        for _ in range(self.take_count()):
            if not ops.shift_nodes(self.store, targets, delta):
                break
            moved = True
        if not moved:
            self.flash("can't move further")
        else:
            self._record_edit("move_down" if delta > 0 else "move_up")
        self.after_change(keep)

    def do_indent(self) -> None:
        targets = self.targets()
        if targets:
            keep = self.cursor
            self.visual_anchor = None
            for _ in range(self.take_count()):
                ops.indent_nodes(self.store, targets)
            self._record_edit("indent")
            self.after_change(keep)

    def do_outdent(self) -> None:
        targets = self.targets()
        root = self.tree.root
        if root is not None:
            # never move a node out of the hoisted subtree (it would vanish from view)
            idx = self.store.index
            kept = [t for t in targets if idx.get(t).parent_id != root]
            if len(kept) < len(targets):
                self.flash("can't outdent past the hoisted node")
            targets = kept
        if targets:
            keep = self.cursor
            self.visual_anchor = None
            for _ in range(self.take_count()):
                cur_targets = targets
                if root is not None:
                    cur_targets = [t for t in targets if self.store.index.get(t).parent_id != root]
                if not cur_targets:
                    break
                ops.outdent_nodes(self.store, cur_targets)
            self._record_edit("outdent")
            self.after_change(keep)

    def _replay_one(self, kind: str, data: dict[str, object]) -> None:
        if kind == "toggle_checkbox":
            cid = self.require_cursor()
            boxes = ops.checkbox_states(self.store, cid)
            if not boxes:
                self.flash("no checkbox fields on this node")
                return
            want = str(data.get("name", ""))
            match = next((f for f, _ in boxes if f.name.casefold() == want.casefold()), None)
            if match is None:
                if len(boxes) == 1:
                    match = boxes[0][0]
                else:
                    raise ValidationError(f"no checkbox field named {want!r} on this node")
            new_state = ops.toggle_checkbox(self.store, [cid], match.name, def_id=match.id)
            self.after_change(cid, f"{match.name}: {F.checkbox_label(new_state)}")
        elif kind == "indent":
            self.do_indent()
        elif kind == "outdent":
            self.do_outdent()
        elif kind == "move_down":
            self.do_move_down()
        elif kind == "move_up":
            self.do_move_up()
        elif kind == "delete":
            self.do_delete()
        elif kind == "paste":
            self._paste(str(data["where"]))
        elif kind == "fill_series":
            self.do_fill_series()
        elif kind == "change_type":
            targets = self.targets()
            if not targets:
                return
            tid = int(data["type_id"])  # type: ignore[arg-type]
            ops.change_node_type(self.store, targets, tid)
            self.after_change(message=f"type set to {T.get_type(self.store, tid).name}")
        elif kind == "add":
            where = str(data["where"])
            name = str(data["name"])
            tid_raw = data.get("type_id")
            tid = int(tid_raw) if tid_raw is not None else None  # type: ignore[arg-type]
            self._create_at(where, name, type_id=tid)
        elif kind == "tags":
            targets = self.targets()
            if not targets:
                return
            add = list(data.get("add") or [])  # type: ignore[arg-type]
            rem = list(data.get("rem") or [])  # type: ignore[arg-type]
            with self.store.action("Edit tags"):
                if add:
                    ops.add_manual_tags(self.store, targets, add)
                if rem:
                    ops.remove_manual_tags(self.store, targets, rem)
            self.after_change(message="tags updated")

    def do_repeat(self) -> None:
        if self._last_edit is None:
            self.flash("nothing to repeat")
            return
        kind, data = self._last_edit
        count = self.take_count()
        self._replaying = True
        saved_count = self._action_count
        self._action_count = None
        try:
            for _ in range(count):
                self._replay_one(kind, data)
        finally:
            self._action_count = saved_count
            self._replaying = False

    # ---- undo ------------------------------------------------------------------------------

    def do_undo(self) -> None:
        self.visual_anchor = None
        count = self.take_count()
        done = 0
        last_label = None
        for _ in range(count):
            label = self.store.undo()
            if label is None:
                break
            done += 1
            last_label = label
        if done == 0:
            msg = "nothing to undo"
        elif done == 1:
            msg = f"undid: {last_label}"
        else:
            msg = f"undid {done} actions (last: {last_label})"
        self.after_change(message=msg)

    def do_redo(self) -> None:
        self.visual_anchor = None
        count = self.take_count()
        done = 0
        last_label = None
        for _ in range(count):
            label = self.store.redo()
            if label is None:
                break
            done += 1
            last_label = label
        if done == 0:
            msg = "nothing to redo"
        elif done == 1:
            msg = f"redid: {last_label}"
        else:
            msg = f"redid {done} actions (last: {last_label})"
        self.after_change(message=msg)

    # ---- other screens -------------------------------------------------------------------

    def do_type_tree(self) -> None:
        from treenode.ui.screens.types import TypeTreeScreen
        self.app.push_screen(TypeTreeScreen())

    def do_branches(self) -> None:
        cid = self.require_cursor()
        from treenode.ui.screens.versioning import NodeBranchesScreen
        self.app.push_screen(NodeBranchesScreen(cid))

    def do_snapshots(self) -> None:
        cid = self.require_cursor()
        from treenode.ui.screens.versioning import NodeSnapshotsScreen
        self.app.push_screen(NodeSnapshotsScreen(cid))

    def do_db_snapshots(self) -> None:
        from treenode.ui.screens.versioning import DbSnapshotsScreen
        self.app.push_screen(DbSnapshotsScreen())

    def do_event_log(self) -> None:
        from treenode.ui.screens.lists import EventLogScreen
        self.app.push_screen(EventLogScreen())

    def do_sync_now(self) -> None:
        self.tapp.trigger_sync(manual=True)

    def do_back(self) -> None:
        pass  # the main screen is never dismissed

    def do_quit(self) -> None:
        self.app.exit()

    async def do_command(self, initial: str = "") -> None:
        text = await self.app.push_screen_wait(CommandPalette(initial))
        if text:
            await self.run_command(text)

    # ---- commands ----------------------------------------------------------------------------

    async def run_command(self, line: str) -> None:
        try:
            argv = shlex.split(line)
        except ValueError:
            argv = line.split()
        if not argv:
            return
        cmd, args = argv[0], argv[1:]
        rest = line.strip()[len(cmd):].strip()
        handler = getattr(self, "cmd_" + cmd.replace("!", "_bang"), None)
        if handler is None:
            raise ValidationError(f"unknown command: {cmd}")
        result = handler(args, rest)
        if hasattr(result, "__await__"):
            await result

    def cmd_q(self, args: list[str], rest: str) -> None:
        self.app.exit()

    def cmd_wq(self, args: list[str], rest: str) -> None:
        self.app.exit()

    def cmd_x(self, args: list[str], rest: str) -> None:
        self.app.exit()

    def cmd_w(self, args: list[str], rest: str) -> None:
        self.flash("already saved")

    async def cmd_new(self, args: list[str], rest: str) -> None:
        tid = T.find_type(self.store, rest).id if rest else await self.pick_type()
        if tid is None:
            return
        name = await self.ask(f"New {T.get_type(self.store, tid).name}:")
        if not name:
            return
        parent = self.cursor if self.cursor is not None else self.tree.root
        nid = ops.create_node(self.store, name, parent, type_id=tid)
        if parent is not None:
            ops.set_expanded(self.store, parent, True)
        self.visual_anchor = None
        self.refresh_tree()
        self.goto(nid, record=False)

    async def cmd_type(self, args: list[str], rest: str) -> None:
        if not rest:
            await self.do_change_type()
            return
        t = T.find_type(self.store, rest)
        ops.change_node_type(self.store, self.targets(), t.id)
        self.after_change(message=f"type set to {t.name}")

    def cmd_types(self, args: list[str], rest: str) -> None:
        self.do_type_tree()

    def cmd_tags(self, args: list[str], rest: str) -> None:
        from treenode.ui.screens.lists import TagBrowserScreen
        q = strip_query_prefix(rest)
        if q:
            run_query(self.store, q)  # validate before opening
        self.app.push_screen(TagBrowserScreen(node_query=q))

    def cmd_trash(self, args: list[str], rest: str) -> None:
        from treenode.ui.screens.lists import TrashScreen
        self.app.push_screen(TrashScreen())

    def cmd_bookmarks(self, args: list[str], rest: str) -> None:
        from treenode.ui.screens.lists import BookmarksScreen
        self.app.push_screen(BookmarksScreen())

    def cmd_bookmark(self, args: list[str], rest: str) -> None:
        ops.set_bookmark(self.store, self.require_cursor(), name=rest or None)
        self.flash("bookmarked")

    def cmd_favourite(self, args: list[str], rest: str) -> None:
        nid = self.require_cursor()
        arg = rest.strip().casefold()
        if arg in ("on", "yes", "1"):
            fav = True
        elif arg in ("off", "no", "0"):
            fav = False
        elif not arg:
            node = self.store.get("node", nid)
            fav = not (node and node.get("favourite"))
        else:
            raise ValidationError("usage: :favourite [on|off]")
        ops.set_node_favourite(self.store, nid, fav)
        self.flash("added to favourites" if fav else "removed from favourites")

    def do_favourites(self) -> None:
        if self.store.readonly and int(self.store.meta_get("schema_version")) < 15:
            raise ValidationError("open this file writable once to enable favourites")
        idx = self.store.index
        items = [PickItem(n["id"], n["name"], idx.path(n["id"], " / "))
                 for n in self.store.read("SELECT id, name FROM node WHERE favourite ORDER BY name COLLATE NOCASE, id")
                 if idx.is_live(n["id"])]
        if not items:
            self.flash("no favourites — star a node with :favourite or * in Details")
            return
        self.app.push_screen(PickerScreen("Favourite lists", items), self._open_favourite)

    def _open_favourite(self, nid: int | None) -> None:
        if nid is None:
            return
        self.store.sync()
        nid, = self.store.resolve_node_ids([nid])
        if not self.store.index.is_live(nid):
            self.flash("favourite no longer available", error=True)
            return
        if self.cursor is not None:
            self.tapp.record_jump(self.cursor)
        self.visual_anchor = None
        self.tapp.selection.clear()
        self.node_source.clear_filter()
        self.tree.root = nid
        self.refresh_tree()
        self.tree.move_cursor(0)
        self.flash("o: add item · g u: zoom out")

    def cmd_favourites(self, args: list[str], rest: str) -> None:
        self.do_favourites()

    def do_pinned_searches(self) -> None:
        items = [PickItem(s["id"], s["name"], note=f"{s.get('view_mode', 'list')} · {s['query']}")
                 for s in self.store.read("SELECT * FROM saved_search WHERE pinned ORDER BY position, id")]
        if not items:
            self.flash("no pinned searches — press p in :searches")
            return
        self.app.push_screen(PickerScreen("Pinned searches", items, allow_fuzzy=False), self._open_pinned)

    def _open_pinned(self, sid: int | None) -> None:
        if sid is None:
            return
        self.store.sync()
        s = self.store.get("saved_search", self.store.resolve_entity_id("saved_search", sid))
        if not s:
            self.flash("search no longer available", error=True)
            return
        try:
            if s.get("view_mode") == "tree":
                self.apply_tree_filter("" if self.node_source.filter_query == s["query"] else s["query"])
            else:
                self.show_results(s["query"], title=s["name"])
        except QueryError as e:
            self.flash(str(e), error=True)

    def cmd_pinned(self, args: list[str], rest: str) -> None:
        self.do_pinned_searches()

    def do_planner(self) -> None:
        self.cmd_planner([], "")

    def cmd_planner(self, args: list[str], rest: str) -> None:
        from treenode.ui.screens.planner import PlannerScreen
        if self.store.readonly and int(self.store.meta_get("schema_version")) < 17:
            raise ValidationError("open this file writable once to enable Planner")
        pid = self.tapp.planner_profile_id
        if args:
            pid = self.store.scalar("SELECT id FROM planner_profile WHERE name = ? COLLATE NOCASE",
                                    (" ".join(args),))
            if pid is None:
                raise ValidationError("unknown profile — use P in :planner to add one")
        self.app.push_screen(PlannerScreen(pid))

    def cmd_searches(self, args: list[str], rest: str) -> None:
        from treenode.ui.screens.lists import SavedSearchesScreen
        self.app.push_screen(SavedSearchesScreen())

    def cmd_voices(self, args: list[str], rest: str) -> None:
        from treenode.ui.screens.lists import VoiceReadoutsScreen
        self.app.push_screen(VoiceReadoutsScreen())

    def cmd_voice(self, args: list[str], rest: str) -> None:
        from treenode.core import voice as V
        from treenode.ui.screens.lists import VoiceReadoutsScreen
        if not args:
            self.app.push_screen(VoiceReadoutsScreen())
            return
        sub = args[0].lower()
        if sub in ("add", "save"):
            if len(args) < 3:
                raise ValidationError("usage: voice add NAME [MAX_WORDS] QUERY")
            name = args[1]
            mw = V.DEFAULT_MAX_WORDS
            parts = rest.split(None, 2)
            tail = parts[2].strip() if len(parts) > 2 else ""
            if len(args) >= 4 and args[2].isdigit():
                mw = int(args[2])
                parts4 = rest.split(None, 3)
                tail = parts4[3].strip() if len(parts4) > 3 else ""
            if len(tail) > 1 and tail[0] == tail[-1] == '"' and tail.count('"') == 2:
                tail = tail[1:-1]
            ops.save_voice_readout(self.store, name, tail, mw)
            self.flash(f"saved voice readout {name!r}")
            return
        if sub in ("delete", "del", "rm"):
            if len(args) < 2:
                raise ValidationError("usage: voice delete NAME")
            target = rest.split(None, 1)[1].strip()
            if len(target) > 1 and target[0] == target[-1] == '"' and target.count('"') == 2:
                target = target[1:-1]
            row = V.find_voice_readout(self.store, target)
            if row is None:
                raise ValidationError(f"no voice readout named {target!r}")
            ops.delete_voice_readout(self.store, row["id"])
            self.flash(f"deleted voice readout {row['name']!r}")
            return
        raise ValidationError("usage: voice [add NAME [MAX_WORDS] QUERY | delete NAME]")

    def cmd_search(self, args: list[str], rest: str) -> None:
        if args and args[0] == "save":
            if len(args) < 3:
                raise ValidationError("usage: search save NAME QUERY")
            name = args[1]
            query = rest.split(None, 2)[2].strip() if len(rest.split(None, 2)) > 2 else ""
            if len(query) > 1 and query[0] == query[-1] == '"' and query.count('"') == 2:
                query = query[1:-1]  # whole query quoted
            clean = strip_query_prefix(query)
            if not clean:
                raise ValidationError("query cannot be empty")
            run_query(self.store, clean)  # validate
            ops.save_search(self.store, name, query)
            self.flash(f"saved search {name!r}")
            return
        q = strip_query_prefix(rest)
        if not q:
            raise ValidationError("usage: search QUERY")
        self.show_results(q)

    def show_results(self, query: str, title: str | None = None) -> None:
        from treenode.ui.screens.lists import SearchResultsScreen
        q = strip_query_prefix(query)
        ids = run_query(self.store, q, root=self.tree.root)
        self.app.push_screen(SearchResultsScreen(q, ids, title, root=self.tree.root))

    def cmd_grep(self, args: list[str], rest: str) -> None:
        q = build_grep_query(rest)
        if not q:
            raise ValidationError("usage: grep TEXT")
        self.show_results(q, title="Grep")

    def cmd_filter(self, args: list[str], rest: str) -> None:
        self.apply_tree_filter(rest)

    def cmd_unfilter(self, args: list[str], rest: str) -> None:
        self.clear_tree_filter()

    def cmd_select(self, args: list[str], rest: str, replace: bool = False) -> None:
        q = strip_query_prefix(rest)
        if not q:
            raise ValidationError("usage: select QUERY")
        ids = run_query(self.store, q, root=self.tree.root)
        sel = self.tapp.selection
        if replace:
            sel.clear()
        sel.update(ids)
        self.refresh_tree()
        self.flash(f"{_plural(len(ids), 'match')}; {len(sel)} selected")

    def cmd_select_bang(self, args: list[str], rest: str) -> None:
        self.cmd_select(args, rest, replace=True)

    async def do_add_node_link(self) -> None:
        if len(self.tapp.selection) != 2:
            raise ValidationError("select exactly two nodes with Space")
        source, target = self.tapp.selection
        idx = self.store.index
        if not idx.is_live(source) or not idx.is_live(target):
            raise NotFoundError("a selected node is no longer in the tree")
        result = await self.app.push_screen_wait(NodeLinkScreen(
            LinkNode(source, idx.get(source).name, idx.path(source, " / ")),
            LinkNode(target, idx.get(target).name, idx.path(target, " / ")),
        ))
        if result is None:
            return
        name, source, target, bidirectional = result

        if bidirectional:
            ops.add_bidirectional_node_link(self.store, source, target, name)
            self.after_change(message=f"added bidirectional link field {name!r}")
            return

        with self.store.action(f"Add node link {name!r}"):
            source, target = self.store.resolve_node_ids([source, target])
            if not idx.is_live(source) or not idx.is_live(target):
                raise NotFoundError("a selected node is no longer in the tree")
            did = ops.add_field_def(self.store, "node", source, name, F.Kind.NODE_LINK)
            ops.set_field_value(self.store, source, did, target)
        self.after_change(message=f"added link field {name!r}")

    async def do_delete_field(self) -> None:
        targets = self.targets()
        if not targets:
            raise ValidationError("no node selected")
        names = ops.adhoc_field_names(self.store, targets)
        if not names:
            self.flash("no custom fields on selection (use T to change node type)")
            return
        items = [PickItem(n, n, f"{cnt} of {len(targets)} selected") for n, cnt in names]
        chosen = await self.app.push_screen_wait(
            PickerScreen(f"Delete custom field on {_plural(len(targets), 'node')}", items))
        if chosen is None:
            return
        cnt = dict(names)[chosen]
        if not await self.confirm(f"Delete custom field {chosen!r} from {_plural(cnt, 'node')}?"):
            return
        n = ops.delete_adhoc_field_from_many(self.store, targets, chosen)
        self.after_change(message=f"deleted field {chosen!r} from {n} node(s)")

    async def cmd_field(self, args: list[str], rest: str) -> None:
        targets = self.targets()
        if not targets:
            raise ValidationError("no node selected")
        if not args:
            names = ops.adhoc_field_names(self.store, targets)
            self.flash("custom fields: " + (", ".join(f"{n} ({c})" for n, c in names) or "none"))
            return
        if args[0] == "add" and len(args) >= 3:
            value = " ".join(args[3:]) or None
            added, skipped = ops.add_adhoc_field_to_many(
                self.store, targets, args[1], args[2], value,
                default_currency=self.tapp.config["default_currency"])
            self.after_change(message=f"added field {args[1]!r} to {added} node(s)"
                              + (f"; {skipped} already had it" if skipped else ""))
        elif args[0] in ("delete", "del", "rm") and len(args) == 1:
            await self.do_delete_field()
        elif args[0] in ("delete", "del", "rm") and len(args) == 2:
            n = ops.delete_adhoc_field_from_many(self.store, targets, args[1])
            self.after_change(message=f"deleted field {args[1]!r} from {n} node(s)")
        else:
            raise ValidationError("usage: field add NAME KIND [VALUE] | field delete [NAME]")

    def cmd_sort(self, args: list[str], rest: str) -> None:
        if not args:
            raise ValidationError("usage: sort name|type|created|modified|FIELD [desc]")
        desc = len(args) > 1 and args[-1].lower() == "desc"
        key = " ".join(args[:-1] if desc else args)
        parent = self.cursor if self.cursor is not None else self.tree.root
        if parent is not None and not self.store.index.has_children(parent):
            parent = self.store.index.get(parent).parent_id
        ops.sort_children(self.store, parent, key, descending=desc)
        self.after_change(message=f"sorted by {key}{' (desc)' if desc else ''}")

    def cmd_clone(self, args: list[str], rest: str) -> None:
        targets = self.targets()
        if not targets:
            return
        deep = not (args and args[0] == "shallow")
        roots = self.store.index.topmost(targets)
        last = self.store.index.get(roots[-1])
        new = ops.clone_nodes(self.store, roots, last.parent_id, last.position + 1, deep=deep)
        self.visual_anchor = None
        self.after_change(new[0], f"cloned {_plural(len(new), 'node')}")

    async def cmd_fill(self, args: list[str], rest: str) -> None:
        if args[:1] == ["preview"] or rest.strip() == "preview":
            await self.do_fill_series_preview()
        else:
            self.do_fill_series()

    def cmd_yank(self, args: list[str], rest: str) -> None:
        cid = self.require_cursor()
        what = args[0] if args else "path"
        if what == "path":
            text = self.store.index.path(cid)
        elif what == "name":
            text = self.store.index.get(cid).name
        else:
            raise ValidationError("usage: yank path|name")
        self.tapp.copy_to_system(text)
        self.flash(f"copied {what}: {text}")

    def cmd_hoist(self, args: list[str], rest: str) -> None:
        self.do_hoist()

    def cmd_unhoist(self, args: list[str], rest: str) -> None:
        keep = self.tree.root
        self.visual_anchor = None
        self.tree.root = None
        self.refresh_tree(keep)

    async def cmd_undo(self, args: list[str], rest: str) -> None:
        if args != ["clear"]:
            raise ValidationError("usage: undo clear")
        if await self.confirm("Clear all undo history?"):
            self.store.clear_undo()
            self.flash("undo history cleared")

    def cmd_branch(self, args: list[str], rest: str) -> None:
        cid = self.require_cursor()
        if not rest:
            self.do_branches()
            return
        from treenode.core import versioning as V
        V.create_branch(self.store, cid, rest, switch=True)
        self.after_change(cid, f"created and switched to branch {rest.strip()!r}")

    def cmd_branches(self, args: list[str], rest: str) -> None:
        self.do_branches()

    def cmd_snapshot(self, args: list[str], rest: str) -> None:
        cid = self.require_cursor()
        from treenode.core import versioning as V
        V.create_node_snapshot(self.store, cid, rest)
        self.after_change(cid, "snapshot saved")

    def cmd_snapshots(self, args: list[str], rest: str) -> None:
        self.do_snapshots()

    def cmd_dbsnapshot(self, args: list[str], rest: str) -> None:
        from treenode.core import versioning as V
        V.create_db_snapshot(self.store, rest)
        self.flash("database snapshot saved")

    def cmd_dbsnapshots(self, args: list[str], rest: str) -> None:
        self.do_db_snapshots()

    def cmd_undolist(self, args: list[str], rest: str) -> None:
        from treenode.ui.screens.lists import UndoHistoryScreen
        self.app.push_screen(UndoHistoryScreen())

    def cmd_log(self, args: list[str], rest: str) -> None:
        from treenode.ui.screens.lists import EventLogScreen
        if args and args[0].lower() in ("here", "node"):
            self.app.push_screen(EventLogScreen(node_id=self.require_cursor()))
        elif not args:
            self.app.push_screen(EventLogScreen())
        else:
            raise ValidationError("usage: log [here]")

    def cmd_sync(self, args: list[str], rest: str) -> None:
        if not args:
            self.tapp.trigger_sync(manual=True)
            return
        sub = args[0].lower()
        if sub == "full":
            self.tapp.trigger_sync(force_full=True, manual=True)
            return
        if sub == "auto":
            if len(args) == 1:
                self.tapp.auto_sync = not self.tapp.auto_sync
            elif args[1].lower() in ("on", "true", "1", "yes"):
                self.tapp.auto_sync = True
            elif args[1].lower() in ("off", "false", "0", "no"):
                self.tapp.auto_sync = False
            else:
                raise ValidationError("usage: sync auto [on|off]")
            self.update_info()
            self.flash(f"background auto-sync {'on' if self.tapp.auto_sync else 'off'}")
            return
        if sub == "status":
            info = self.store.remote_info()
            if info is None:
                self.flash("standalone local database (no remote)")
                return
            auto = "on" if self.tapp.auto_sync else "off"
            self.flash(
                ("remote read-only · " if info["readonly"] else "")
                + f"{info['url']} · seq {info['seq']} · {info['pending']} pending"
                f" · {info['conflicts']} conflict(s) · auto {auto}"
            )
            return
        raise ValidationError("usage: sync [full | auto [on|off] | status]")

    def cmd_conflicts(self, args: list[str], rest: str) -> None:
        from treenode.ui.screens.lists import ConflictsScreen
        self.app.push_screen(ConflictsScreen())

    def cmd_import(self, args: list[str], rest: str) -> None:
        from pathlib import Path

        where: str | None = None
        merge = False
        merge_key: str | None = None
        pos_args: list[str] = []
        i = 0
        while i < len(args):
            a = args[i]
            if a in ("--child", "--below", "--above", "--top"):
                w = a[2:]
                if where is not None and where != w:
                    raise ValidationError("choose only one of --child, --below, --above, --top")
                where = w
            elif a == "--merge":
                merge = True
            elif a == "--merge-key":
                if i + 1 >= len(args):
                    raise ValidationError("--merge-key requires a field name")
                i += 1
                merge_key = args[i]
                merge = True
            elif a.startswith("--merge-key="):
                merge_key = a.split("=", 1)[1]
                if not merge_key:
                    raise ValidationError("--merge-key requires a field name")
                merge = True
            elif a.startswith("--"):
                raise ValidationError(f"unknown option: {a}")
            else:
                pos_args.append(a)
            i += 1

        if len(pos_args) == 1:
            fmt, path = None, pos_args[0]
        elif len(pos_args) == 2 and pos_args[0] in FORMATS:
            fmt, path = pos_args
        else:
            raise ValidationError(
                "usage: import [FMT] PATH [--child|--below|--above|--top] [--merge] [--merge-key FIELD]"
            )
        if not path.strip():
            raise ValidationError("import path cannot be empty")

        placement = where or "child"
        anchor = None if placement == "top" else (self.cursor if self.cursor is not None else self.tree.root)
        stats: dict[str, int] = {}
        try:
            new = import_file(
                self.store,
                fmt,
                Path(path).expanduser(),
                where=placement,
                target_id=anchor,
                merge=merge,
                merge_key=merge_key,
                stats=stats,
            )
        except OSError as e:
            raise ValidationError(str(e)) from e
        if placement == "child" and anchor is not None:
            ops.set_expanded(self.store, anchor, True)
        if merge:
            msg = f"merged: {stats.get('created', 0)} created, {stats.get('updated', 0)} updated"
        else:
            msg = f"imported {_plural(len(new), 'top-level node')}"
        self.after_change(new[0] if new else None, msg)

    def cmd_export(self, args: list[str], rest: str) -> None:
        from pathlib import Path

        sub = False
        pos_args: list[str] = []
        for a in args:
            if a == "--subtree":
                sub = True
            elif a.startswith("--"):
                raise ValidationError(f"unknown option: {a}")
            else:
                pos_args.append(a)
        if len(pos_args) == 1:
            fmt, path = None, pos_args[0]
        elif len(pos_args) == 2 and pos_args[0] in FORMATS:
            fmt, path = pos_args
        else:
            raise ValidationError("usage: export [FMT] PATH [--subtree]")
        if not path.strip():
            raise ValidationError("export path cannot be empty")
        if sub:
            roots = self.targets()
            if not roots:
                raise ValidationError("no node selected to export")
        else:
            roots = None if self.tree.root is None else [self.tree.root]
        try:
            export_file(self.store, fmt, Path(path).expanduser(), roots)
        except OSError as e:
            raise ValidationError(str(e)) from e
        self.flash(f"exported to {path}")

    def cmd_check(self, args: list[str], rest: str) -> None:
        from treenode.ui.screens.lists import CheckScreen
        if "--repair" in args:
            issues = checkmod.repair(self.store)
            self.refresh_tree()
            self.flash(f"repaired {_plural(len([i for i in issues if i.repairable]), 'issue')}")
            remaining = checkmod.check(self.store)
        else:
            remaining = checkmod.check(self.store)
        if not remaining:
            self.flash("no problems found")
            return
        self.app.push_screen(CheckScreen(remaining))

    def cmd_backup(self, args: list[str], rest: str) -> None:
        import sqlite3

        if self.store.path is None:
            raise ValidationError("in-memory database")
        try:
            dest = backup(self.store.path, max(1, self.tapp.config["backup"]["keep"]), self.store.conn)
        except (OSError, sqlite3.Error) as e:
            raise ValidationError(str(e)) from e
        self.flash(f"backed up to {dest}")

    def cmd_expand(self, args: list[str], rest: str) -> None:
        self._fold_all(True, self.cursor)

    def cmd_collapse(self, args: list[str], rest: str) -> None:
        self._fold_all(False, self.cursor)

    def cmd_help(self, args: list[str], rest: str) -> None:
        self.do_help()

    async def cmd_sheet(self, args: list[str], rest: str) -> None:
        await self.do_spreadsheet()


__all__ = ["TreeScreen", "TreenodeError"]
