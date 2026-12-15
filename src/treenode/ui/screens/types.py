"""Type tree, type editor and field-definition editor (SPEC §5, §6)."""

from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual.app import ComposeResult

from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.fields import FieldDef, Kind
from treenode.core.tags import normalize_tag
from treenode.db.schema import ROOT_TYPE_ID
from treenode.errors import TypeInUseError, ValidationError
from treenode.ui.base import BaseScreen
from treenode.ui.keymap import LIST_KEYS
from treenode.ui.screens.picker import PickerScreen, PickItem
from treenode.ui.sources import TypeSource
from treenode.ui.widgets import RowList, TreeView

TYPE_TREE_KEYS = LIST_KEYS | {
    "back": ["q", "escape", "g t"],
    "collapse_or_parent": ["left"],
    "go_parent": ["h"],
    "expand_or_child": ["l", "right"],
    "fold_toggle": ["z a"],
    "add_sibling_below": ["o"],
    "add_sibling_above": ["O"],
    "add_child": ["a"],
    "rename": ["i"],
    "edit": ["e", "enter"],
    "delete": ["d d"],
    "move_down": ["J"],
    "move_up": ["K"],
    "indent": [">"],
    "outdent": ["<"],
    "move_to": ["M"],
    "show_nodes": ["s"],
    "undo": ["u"],
    "redo": ["ctrl+r"],
}


async def pick_type(screen: BaseScreen, title: str, exclude: set[int] | None = None) -> int | None:
    items = []
    for t in T.all_types(screen.store):
        if exclude and t.id in exclude:
            continue
        items.append(PickItem(t.id, t.name, " / ".join(x.name for x in T.type_chain(screen.store, t.id))))
    items.sort(key=lambda i: i.path.casefold())
    return await screen.app.push_screen_wait(PickerScreen(title, items))


class TypeTreeScreen(BaseScreen):
    KEYMAP = TYPE_TREE_KEYS
    SCREEN_NAME = "types"
    TITLE_TEXT = "Types  (o/a: add · e: edit · dd: delete · J/K >/< M: move · s: show nodes · q: back)"

    def compose_body(self) -> ComposeResult:
        yield TreeView(TypeSource(self.store), id="types")

    @property
    def tree(self) -> TreeView:
        return self.query_one("#types", TreeView)

    def on_mount(self) -> None:
        super().on_mount()
        self.tree.rebuild()
        self.tree.focus()

    def on_screen_resume(self) -> None:
        self.tree.rebuild()

    def on_external_change(self) -> None:
        keep = self.tree.cursor_id
        if keep is not None:
            keep = self.store.resolve_entity_id("type", keep)
        self.tree.rebuild(keep=keep)

    def require_cursor(self) -> int:
        cid = self.tree.cursor_id
        if cid is None:
            raise ValidationError("no type selected")
        return cid

    def do_collapse_or_parent(self) -> None:
        cid = self.tree.cursor_id
        if cid is None:
            return
        if cid in self.tree.expanded and self.tree.source.has_children(cid):
            self.tree.set_expanded(cid, False)
        else:
            self.do_go_parent()

    def do_go_parent(self) -> None:
        """h: the parent type, collapsing nothing."""
        cid = self.tree.cursor_id
        if cid is None:
            return
        p = T.get_type(self.store, cid).parent_id
        if p is not None and (i := self.tree.index_of(p)) is not None:
            self.tree.move_cursor(i)

    def do_expand_or_child(self) -> None:
        cid = self.tree.cursor_id
        if cid is None or not self.tree.source.has_children(cid):
            return
        if cid not in self.tree.expanded:
            self.tree.set_expanded(cid, True)
        else:
            self.tree.move_by(1)

    def do_fold_toggle(self) -> None:
        cid = self.tree.cursor_id
        if cid is not None:
            self.tree.set_expanded(cid, cid not in self.tree.expanded)

    async def _add(self, where: str) -> None:
        cid = self.require_cursor()
        t = T.get_type(self.store, cid)
        if where == "child" or t.parent_id is None:
            parent, pos = cid, None
        else:
            parent, pos = t.parent_id, t.position + (1 if where == "below" else 0)
        name = await self.ask("New type name:")
        if not name or not name.strip():
            return
        tid = ops.create_type(self.store, name, parent, pos)
        self.tree.rebuild(keep=tid)
        self.tree.reveal(tid)

    async def do_add_sibling_below(self) -> None:
        await self._add("below")

    async def do_add_sibling_above(self) -> None:
        await self._add("above")

    async def do_add_child(self) -> None:
        await self._add("child")

    async def do_rename(self) -> None:
        cid = self.require_cursor()
        old = T.get_type(self.store, cid).name
        name = await self.ask("Rename type:", old)
        if name and name != old:
            ops.rename_type(self.store, cid, name)
            self.tree.rebuild()

    def do_edit(self) -> None:
        self.app.push_screen(TypeEditorScreen(self.require_cursor()))

    async def do_delete(self) -> None:
        cid = self.require_cursor()
        t = T.get_type(self.store, cid)
        try:
            if not await self.confirm(f"Delete type {t.name!r}?"):
                return
            ops.delete_type(self.store, cid)
        except TypeInUseError as e:
            parent = T.get_type(self.store, t.parent_id).name  # type: ignore[arg-type]
            if not await self.confirm(f"{e}. Reassign them to {parent!r} and delete?"):
                return
            ops.delete_type(self.store, cid, reassign=True)
        self.tree.rebuild()
        self.flash(f"deleted type {t.name!r} (u to undo)")

    def _move(self, parent: int, pos: int | None) -> None:
        cid = self.require_cursor()
        ops.move_type(self.store, cid, parent, pos)
        self.tree.rebuild(keep=cid)
        self.tree.reveal(cid)

    def do_move_down(self) -> None:
        t = T.get_type(self.store, self.require_cursor())
        if t.parent_id is not None:
            self._move(t.parent_id, t.position + 1)

    def do_move_up(self) -> None:
        t = T.get_type(self.store, self.require_cursor())
        if t.parent_id is not None and t.position > 0:
            self._move(t.parent_id, t.position - 1)

    def do_indent(self) -> None:
        t = T.get_type(self.store, self.require_cursor())
        if t.parent_id is None or t.position == 0:
            return
        prev = T.child_types(self.store, t.parent_id)[t.position - 1]
        self._move(prev.id, None)

    def do_outdent(self) -> None:
        t = T.get_type(self.store, self.require_cursor())
        if t.parent_id is None or t.parent_id == ROOT_TYPE_ID:
            return
        parent = T.get_type(self.store, t.parent_id)
        assert parent.parent_id is not None
        self._move(parent.parent_id, parent.position + 1)

    async def do_move_to(self) -> None:
        cid = self.require_cursor()
        dest = await pick_type(self, "Move type under…", set(T.type_subtree(self.store, cid)))
        if dest is not None:
            self._move(dest, None)

    def do_show_nodes(self) -> None:
        t = T.get_type(self.store, self.require_cursor())
        from treenode.ui.screens.lists import SearchResultsScreen
        from treenode.core.query import run_query
        if '"' in t.name:
            sub = set(T.type_subtree(self.store, t.id))
            ids = [nid for nid in self.store.index.walk() if self.store.index.get(nid).type_id in sub]
            self.app.push_screen(SearchResultsScreen(t.name, ids, title="Type", fixed=True))
        else:
            q = f'type:"{t.name}"'
            self.app.push_screen(SearchResultsScreen(q, run_query(self.store, q)))

    def do_undo(self) -> None:
        label = self.store.undo()
        self.flash(f"undid: {label}" if label else "nothing to undo")
        self.tree.rebuild()

    def do_redo(self) -> None:
        label = self.store.redo()
        self.flash(f"redid: {label}" if label else "nothing to redo")
        self.tree.rebuild()


# ---- type editor ------------------------------------------------------------------

@dataclass(slots=True)
class TRow:
    kind: str           # name icon color tags parent header own inherited blank
    text: Text
    field: FieldDef | None = None
    override: FieldDef | None = None


TYPE_EDIT_KEYS = LIST_KEYS | {
    "edit": ["enter", "i", "e"],
    "add_field": ["a"],
    "delete": ["d d"],
    "override": ["o"],
    "undo": ["u"],
    "redo": ["ctrl+r"],
}


class TypeEditorScreen(BaseScreen):
    KEYMAP = TYPE_EDIT_KEYS
    SCREEN_NAME = "type_editor"

    def __init__(self, type_id: int):
        super().__init__()
        self.type_id = type_id
        self.rows: list[TRow] = []

    def compose_body(self) -> ComposeResult:
        yield RowList(id="type-rows")

    @property
    def lst(self) -> RowList:
        return self.query_one("#type-rows", RowList)

    def on_mount(self) -> None:
        super().on_mount()
        self.reload()
        self.lst.focus()

    def on_screen_resume(self) -> None:
        self.reload()

    def _line(self, label: str, value: str | Text, style: str = "") -> Text:
        t = Text.assemble((f"{label:<16}", "bold"))
        t.append_text(value if isinstance(value, Text) else Text(value, style=style))
        return t

    def reload(self) -> None:
        s = self.store
        self.type_id = s.resolve_entity_id("type", self.type_id)
        if s.read_one("SELECT 1 FROM type WHERE id = ?", (self.type_id,)) is None:
            self.dismiss(None)
            return
        t = T.get_type(s, self.type_id)
        self.set_title(f"Type — {t.name}   (enter: edit · a: add field · o: override inherited · dd: delete/unoverride)")
        rows: list[TRow] = []
        rows.append(TRow("name", self._line("Name", t.name + ("  (built-in)" if t.builtin else ""))))
        chain = " ▸ ".join(x.name for x in T.type_chain(s, self.type_id)[:-1]) or "—"
        rows.append(TRow("parent", self._line("Inherits from", chain, "dim")))
        rows.append(TRow("icon", self._line("Icon", t.icon or "— (inherited: "
                                            f"{T.effective_icon(s, self.type_id) or 'none'})")))
        rows.append(TRow("color", self._line("Colour", t.color or "— (inherited: "
                                             f"{T.effective_color(s, self.type_id) or 'none'})")))
        own_tags = T.own_default_tags(s, self.type_id)
        inh = T.default_tags(s, self.type_id) - set(own_tags)
        tg = Text(" ".join("#" + x for x in own_tags) or "—")
        if inh:
            tg.append("   inherited: " + " ".join("#" + x for x in sorted(inh)), style="dim")
        rows.append(TRow("tags", self._line("Default tags", tg)))
        child = T.effective_child_type(s, self.type_id)
        if t.child_type_id:
            ct = T.get_type(s, t.child_type_id).name
        elif child:
            ct = f"— (inherited: {T.get_type(s, child).name})"
        else:
            ct = "— (plain Node)"
        rows.append(TRow("child", self._line("Children are", ct)))
        rows.append(TRow("blank", Text("")))
        rows.append(TRow("header", Text("Fields", style="bold underline")))
        own = [d for d in T.own_field_defs(s, "type", self.type_id) if d.overrides_def_id is None]
        overrides = {d.overrides_def_id: d for d in T.own_field_defs(s, "type", self.type_id)
                     if d.overrides_def_id is not None}
        eff = {d.id: d for d in T.effective_type_fields(s, self.type_id)}
        if not eff:
            rows.append(TRow("blank", Text("  (none — press a to add)", style="dim italic")))
        for d in own:
            rows.append(TRow("own", self._line("  " + d.name, _def_summary(eff.get(d.id, d))), field=d))
        for d in T.effective_type_fields(s, self.type_id):
            if d.owner_id == self.type_id:
                continue
            src = T.get_type(s, d.owner_id).name
            txt = _def_summary(d)
            txt.append(f"   from {src}" + ("  (overridden here)" if d.id in overrides else ""),
                       style="dim italic")
            rows.append(TRow("inherited", self._line("  " + d.name, txt), field=d,
                             override=overrides.get(d.id)))
        self.rows = rows
        self.lst.set_rows([r.text for r in rows])

    @property
    def row(self) -> TRow | None:
        i = self.lst.cursor
        return self.rows[i] if 0 <= i < len(self.rows) else None

    async def do_edit(self) -> None:
        row = self.row
        if row is None:
            return
        s, tid = self.store, self.type_id
        t = T.get_type(s, tid)
        match row.kind:
            case "name":
                name = await self.ask("Type name:", t.name)
                if name and name != t.name:
                    ops.rename_type(s, tid, name)
            case "icon":
                v = await self.ask("Icon (one glyph, empty = inherit):", t.icon or "")
                if v is not None:
                    ops.set_type_style(s, tid, icon=v.strip() or None, color=t.color)
            case "color":
                v = await self.ask("Colour (e.g. red, #ff8800; empty = inherit):", t.color or "")
                if v is not None:
                    ops.set_type_style(s, tid, icon=t.icon, color=v.strip() or None)
            case "tags":
                have = T.own_default_tags(s, tid)
                v = await self.ask("Default tags:", " ".join("#" + x for x in have))
                if v is not None:
                    ops.set_type_default_tags(s, tid, [normalize_tag(x) for x in v.split()])
            case "child":
                items = [PickItem(0, "(none — inherit / plain Node)")] + [
                    PickItem(x.id, x.name, " / ".join(y.name for y in T.type_chain(s, x.id)))
                    for x in T.all_types(s)]
                v = await self.app.push_screen_wait(PickerScreen("New children are…", items))
                if v is not None:
                    ops.set_type_child_type(s, tid, v or None)
            case "own":
                assert row.field is not None
                self.app.push_screen(FieldDefScreen(row.field.id))
                return
            case "inherited":
                self.do_override()
                return
        self.reload()

    async def do_add_field(self) -> None:
        name = await self.ask("New field name:")
        if not name or not name.strip():
            return
        kind = await self.app.push_screen_wait(PickerScreen(
            f"Kind of field {name!r}", [PickItem(k, k.value) for k in Kind], allow_fuzzy=False))
        if kind is None:
            return
        opts: dict[str, Any] = {}
        if kind is Kind.ENUM:
            vals = await self.ask("Allowed values (comma-separated):")
            if not vals:
                return
            opts["enum_values"] = [v.strip() for v in vals.split(",") if v.strip()]
        did = ops.add_field_def(self.store, "type", self.type_id, name, kind, **opts)
        self.reload()
        self.app.push_screen(FieldDefScreen(did))

    async def do_delete(self) -> None:
        row = self.row
        if row is None or row.field is None:
            return
        if row.kind == "own":
            n = self.store.scalar("SELECT COUNT(*) FROM field_value WHERE field_def_id = ?",
                                  (row.field.id,))
            if await self.confirm(f"Delete field {row.field.name!r} ({n} values)?"):
                ops.delete_field_def(self.store, row.field.id)
        elif row.kind == "inherited":
            if row.override is None:
                raise ValidationError("inherited field — delete it on the type that defines it")
            ops.set_field_override(self.store, self.type_id, row.field.id)
            self.flash("override removed")
        self.reload()

    def do_override(self) -> None:
        row = self.row
        if row is None or row.kind != "inherited" or row.field is None:
            raise ValidationError("choose an inherited field to override")
        self.app.push_screen(FieldDefScreen(row.field.id, override_type=self.type_id))

    def do_undo(self) -> None:
        label = self.store.undo()
        self.flash(f"undid: {label}" if label else "nothing to undo")
        self.reload()

    def do_redo(self) -> None:
        label = self.store.redo()
        self.flash(f"redid: {label}" if label else "nothing to redo")
        self.reload()


def _def_summary(d: FieldDef) -> Text:
    parts = [d.kind.value]
    if d.required:
        parts.append("required")
    if d.default_value is not None:
        parts.append(f"default={d.default_value}")
    if d.min_value is not None:
        parts.append(f"min={d.min_value}")
    if d.max_value is not None:
        parts.append(f"max={d.max_value}")
    if d.regex is not None:
        parts.append(f"/{d.regex}/")
    if d.enum_values:
        parts.append("{" + ",".join(d.enum_values) + "}")
    if d.rollup and d.rollup != "none":
        parts.append(f"rollup={d.rollup}")
    if d.allow_cancelled:
        parts.append("allow_cancelled")
    return Text("  ".join(parts))


# ---- field definition editor ------------------------------------------------------------

FIELD_KEYS = LIST_KEYS | {"edit": ["enter", "i", "e"], "clear": ["d d", "x"],
                          "undo": ["u"], "redo": ["ctrl+r"]}

OPTION_LABELS = [("name", "Name"), ("kind", "Kind"), ("required", "Required"),
                 ("default_value", "Default"), ("min_value", "Min"), ("max_value", "Max"),
                 ("regex", "Regex"), ("enum_values", "Enum values"), ("rollup", "Rollup"),
                 ("allow_cancelled", "Allow cancelled")]


class FieldDefScreen(BaseScreen):
    """Edit a field definition (type or ad-hoc). With override_type, edits that
    subtype's override of an inherited definition instead."""

    KEYMAP = FIELD_KEYS
    SCREEN_NAME = "field"

    def __init__(self, def_id: int, override_type: int | None = None):
        super().__init__()
        self.def_id = def_id
        self.override_type = override_type
        self.keys: list[str] = []

    def compose_body(self) -> ComposeResult:
        yield RowList(id="field-rows")

    @property
    def lst(self) -> RowList:
        return self.query_one("#field-rows", RowList)

    def on_mount(self) -> None:
        super().on_mount()
        self.reload()
        self.lst.focus()

    def current(self) -> FieldDef:
        if self.override_type is not None:
            for d in T.effective_type_fields(self.store, self.override_type):
                if d.id == self.def_id:
                    return d
        return ops.get_field_def(self.store, self.def_id)

    def reload(self) -> None:
        self.def_id = self.store.resolve_entity_id("field_def", self.def_id)
        if self.override_type is not None:
            self.override_type = self.store.resolve_entity_id("type", self.override_type)
        if self.store.get("field_def", self.def_id) is None:
            self.dismiss(None)
            return
        if self.override_type is not None and self.store.get("type", self.override_type) is None:
            self.dismiss(None)
            return
        d = self.current()
        if d.is_adhoc and d.owner_id not in self.store.index:
            self.dismiss(None)
            return
        if self.override_type is not None:
            tname = T.get_type(self.store, self.override_type).name
            self.set_title(f"Override of {d.name!r} on {tname}  (enter: edit · dd: reset option)")
        else:
            owner = ("node " + self.store.index.path(d.owner_id) if d.is_adhoc
                     else "type " + T.get_type(self.store, d.owner_id).name)
            self.set_title(f"Field {d.name!r} of {owner}  (enter: edit · dd: clear option)")
        rows, self.keys = [], []
        for key, label in OPTION_LABELS:
            if key == "allow_cancelled" and d.kind is not Kind.CHECKBOX:
                continue
            v = getattr(d, key)
            if key == "kind":
                v = d.kind.value
            elif key == "enum_values":
                v = ", ".join(v) if v else None
            elif key in ("required", "allow_cancelled"):
                v = "yes" if v else "no"
            t = Text.assemble((f"{label:<16}", "bold"))
            locked = self.override_type is not None and key in ("name", "kind")
            t.append("—" if v is None else str(v), style="dim" if v is None or locked else "")
            if locked:
                t.append("  (fixed by base type)", style="dim italic")
            rows.append(t)
            self.keys.append(key)
        self.lst.set_rows(rows)

    def _apply(self, **opts: Any) -> None:
        d = self.current()
        if self.override_type is not None:
            merged = {k: getattr(d, k) for k in F.OPTION_KEYS} | opts
            ops.set_field_override(self.store, self.override_type, self.def_id, **merged)
        else:
            cur = self.tapp.config["default_currency"]
            ops.update_field_def(self.store, self.def_id, default_currency=cur, **opts)

    async def do_edit(self) -> None:
        i = self.lst.cursor
        if not 0 <= i < len(self.keys):
            return
        key = self.keys[i]
        d = self.current()
        if self.override_type is not None and key in ("name", "kind"):
            raise ValidationError("name and kind are fixed by the base type")
        if key == "name":
            v = await self.ask("Field name:", d.name)
            if v and v != d.name:
                ops.update_field_def(self.store, self.def_id, name=v)
        elif key == "kind":
            k = await self.app.push_screen_wait(PickerScreen(
                "Convert all values to kind", [PickItem(k, k.value) for k in Kind], allow_fuzzy=False))
            if k is not None and k is not d.kind:
                ops.update_field_def(self.store, self.def_id, kind=k,
                                     default_currency=self.tapp.config["default_currency"])
        elif key == "required":
            self._apply(required=not d.required)
        elif key == "allow_cancelled":
            self._apply(allow_cancelled=not d.allow_cancelled)
        elif key == "rollup":
            r = await self.app.push_screen_wait(PickerScreen(
                "Rollup", [PickItem(x, x) for x in ("none", "sum", "count", "avg", "min", "max")],
                allow_fuzzy=False))
            if r is not None:
                self._apply(rollup=None if r == "none" else r)
        elif key == "enum_values":
            v = await self.ask("Allowed values (comma-separated):", ", ".join(d.enum_values or []))
            if v is not None:
                vals = [x.strip() for x in v.split(",") if x.strip()]
                self._apply(enum_values=vals or None)
        else:
            v = await self.ask(f"{dict(OPTION_LABELS)[key]}:", getattr(d, key) or "")
            if v is not None:
                self._apply(**{key: v.strip() or None})
        self.reload()

    def do_clear(self) -> None:
        i = self.lst.cursor
        if not 0 <= i < len(self.keys):
            return
        key = self.keys[i]
        if key in ("name", "kind"):
            raise ValidationError(f"{key} cannot be cleared")
        self._apply(**{key: False if key in ("required", "allow_cancelled") else None})
        self.reload()

    def do_undo(self) -> None:
        label = self.store.undo()
        self.flash(f"undid: {label}" if label else "nothing to undo")
        self.reload()

    def do_redo(self) -> None:
        label = self.store.redo()
        self.flash(f"redid: {label}" if label else "nothing to redo")
        self.reload()
