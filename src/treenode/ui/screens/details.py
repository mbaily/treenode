"""Node details screen (SPEC §7): name, type, tags, notes, fields, rollups."""

import webbrowser
from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual.app import ComposeResult

from treenode.core import fields as F
from treenode.core import nodedoc, ops, subtreedoc
from treenode.core import typesys as T
from treenode.core.fields import FieldDef, Kind
from treenode.core.rollup import rollups
from treenode.core.tags import normalize_tag
from treenode.errors import NotFoundError, ValidationError
from treenode.ui.base import BaseScreen
from treenode.ui.keymap import LIST_KEYS
from treenode.ui.screens.picker import PickerScreen, PickItem, node_items
from treenode.ui.widgets import RowList

DETAIL_KEYS = LIST_KEYS | {
    "edit": ["enter", "i"],
    "spreadsheet": ["S"],
    "view_notes": ["v"],
    "edit_notes": ["E"],
    "edit_in_editor": ["ctrl+g"],
    "add_field": ["a"],
    "clear_value": ["d d", "delete"],
    "delete_field": ["D"],
    "field_def": ["f"],
    "promote": ["P"],
    "move_field": ["M"],
    "follow_link": ["g d"],
    "open_url": ["g x"],
    "change_type": ["T"],
    "edit_tags": ["#"],
    "toggle_favourite": ["*"],
    "branches": ["B"],
    "snapshots": ["s"],
    "event_log": ["L"],
    "undo": ["u"],
    "redo": ["ctrl+r"],
}

LABEL_W = 16


@dataclass(slots=True)
class Row:
    kind: str            # name type path tags notes created modified header field rollup blank
    text: Text
    field: FieldDef | None = None
    value: Any = None


class DetailsScreen(BaseScreen):
    KEYMAP = DETAIL_KEYS
    SCREEN_NAME = "details"

    def __init__(self, node_id: int):
        super().__init__()
        self.node_id = node_id
        self.rows: list[Row] = []

    def compose_body(self) -> ComposeResult:
        yield RowList(id="details")

    @property
    def lst(self) -> RowList:
        return self.query_one("#details", RowList)

    def on_mount(self) -> None:
        super().on_mount()
        self.reload()
        self.lst.focus()

    def on_screen_resume(self) -> None:
        self.reload()

    # ---- content ------------------------------------------------------------------

    def _line(self, label: str, value: str | Text, value_style: str = "") -> Text:
        t = Text.assemble((f"{label:<{LABEL_W}}", "bold"))
        t.append_text(value if isinstance(value, Text) else Text(value, style=value_style))
        return t

    def reload(self) -> None:
        store = self.store
        self.node_id = store.resolve_entity_id("node", self.node_id)
        if not store.index.is_live(self.node_id):
            self.dismiss(None)
            return
        cfg = self.tapp.config
        node = store.get("node", self.node_id)
        assert node is not None
        tinfo = T.get_type(store, node["type_id"])
        self.set_title(f"Details — {node['name']}")
        rows: list[Row] = []
        add = rows.append
        add(Row("name", self._line("Name", node["name"])))
        chain = " ▸ ".join(t.name for t in T.type_chain(store, tinfo.id))
        add(Row("type", self._line("Type", chain)))
        add(Row("path", self._line("Path", store.index.path(self.node_id, " / "), "dim")))
        tags = ops.effective_tags(store, self.node_id)
        tt = Text()
        for tag in sorted(tags):
            src = tags[tag]
            mark = "".join(s[0] for s in sorted(src))  # m, p, t
            tt.append(f"#{tag}", style="bold" if "manual" in src else "")
            tt.append(f"({mark}) ", style="dim")
        add(Row("tags", self._line("Tags", tt if tags else Text("—", style="dim"))))
        fav = bool(node.get("favourite"))
        add(Row("favourite", self._line("Favourite", "★ yes (open with g f from tree)" if fav else "—",
                                        "bold yellow" if fav else "dim")))
        add(Row("created", self._line("Created", _local(node["created_at"]), "dim")))
        add(Row("modified", self._line("Modified", _local(node["modified_at"]), "dim")))
        notes = node["notes"]
        first, *more = notes.split("\n") if notes else ["—"]
        add(Row("notes", self._line("Notes", first + (f"  (+{len(more)} lines)" if more else ""),
                                    "" if notes else "dim")))
        for extra in more[:20]:
            add(Row("notes", Text(" " * LABEL_W + extra, style="italic")))
        from treenode.core import versioning as _V
        brs = _V.list_branches(store, self.node_id)
        snaps = _V.list_node_snapshots(store, self.node_id)
        cur_br = next((b.name for b in brs if b.is_active), _V.MAIN_BRANCH)
        bt = Text(f"⎇ {cur_br}", style="bold cyan" if cur_br != _V.MAIN_BRANCH else "")
        bt.append(f"   ({len(brs) or 1} branch(es), {len(snaps)} snapshot(s) · B: branches · s: snapshots)", style="dim")
        add(Row("branch", self._line("Branch", bt)))
        add(Row("blank", Text("")))
        add(Row("header", Text("Fields  (a: add ad-hoc · enter: edit · f: definition · M: move · D: delete ad-hoc)",
                               style="bold underline")))
        vals = ops.node_values(store, self.node_id)
        missing = {d.id for d in ops.missing_required(store, self.node_id)}
        defs = ops.node_fields(store, self.node_id)
        if not defs:
            add(Row("blank", Text("  (no fields)", style="dim italic")))
        for d in defs:
            v = vals.get(d.id)
            if d.id in vals:
                if d.kind is Kind.NODE_LINK:
                    from treenode.core import versioning as _V
                    if store.index.is_live(v):
                        shown = store.index.path(v)
                    elif v in store.index and store.index.is_in_inactive_branch(v):
                        bname = _V.inactive_branch_label(store, v) or "inactive"
                        shown = f"{store.index.get(v).name} (in branch '{bname}')"
                    elif v in store.index:
                        shown = f"#{v} (in trash)"
                    else:
                        shown = f"#{v} (missing)"
                elif d.kind is Kind.CHECKBOX:
                    if v == F.CANCELLED:
                        vt = Text("☒ cancelled", style="bold red")
                    elif v:
                        vt = Text("☑", style="bold green")
                    else:
                        vt = Text("☐")
                else:
                    shown = F.format_value(d.kind, v, date_format=cfg["date_format"],
                                           datetime_format=cfg["datetime_format"])
                    vt = Text(shown.split("\n")[0] + (" …" if "\n" in shown else ""))
                if d.kind is Kind.NODE_LINK:
                    vt = Text(shown.split("\n")[0] + (" …" if "\n" in shown else ""))
            else:
                vt = Text("—", style="dim")
            if d.id in missing:
                vt.append("  required!", style="bold red")
            meta = f"  [{d.kind.value}{', ad-hoc' if d.is_adhoc else ''}{', req' if d.required else ''}]"
            vt.append(meta, style="dim")
            add(Row("field", self._line("  " + d.name, vt), field=d, value=v))
        ru = rollups(store, self.node_id)
        ru = [r for r in ru if r.count]
        if ru:
            add(Row("blank", Text("")))
            add(Row("header", Text("Rollups (over descendants)", style="bold underline")))
            for r in ru:
                add(Row("rollup", self._line(f"  {r.func}({r.field})", f"{r.format()}  [{r.count} values]")))
        self.rows = rows
        self.lst.set_rows([r.text for r in rows])

    @property
    def row(self) -> Row | None:
        i = self.lst.cursor
        return self.rows[i] if 0 <= i < len(self.rows) else None

    def _select_field(self, def_id: int) -> None:
        for i, r in enumerate(self.rows):
            if r.field is not None and r.field.id == def_id:
                self.lst.move_cursor(i)
                return

    # ---- actions -----------------------------------------------------------------------

    async def do_edit(self) -> None:
        row = self.row
        if row is None:
            return
        store = self.store
        match row.kind:
            case "name":
                old = store.index.get(self.node_id).name
                name = await self.ask("Name:", old)
                if name is not None and name != old:
                    ops.rename_node(store, self.node_id, name)
            case "type":
                await self.do_change_type()
                return
            case "branch":
                self.do_branches()
                return
            case "tags":
                await self.do_edit_tags()
                return
            case "favourite":
                self.do_toggle_favourite()
                return
            case "notes":
                await self.do_edit_notes()
                return
            case "field":
                assert row.field is not None
                await self.edit_value(row.field, row.value)
                return
            case _:
                return
        self.reload()

    async def do_edit_in_editor(self) -> None:
        await edit_node_in_editor(self, self.node_id)
        self.reload()

    async def edit_value(self, d: FieldDef, current: Any) -> None:
        store = self.store
        nid = self.node_id
        if d.kind is Kind.CHECKBOX:
            ops.set_field_value(store, nid, d.id, F.next_checkbox_state(current, d.allow_cancelled))
        elif d.kind is Kind.BOOLEAN:
            ops.set_field_value(store, nid, d.id, not bool(current))
        elif d.kind is Kind.ENUM and d.enum_values:
            items = [PickItem(v, v) for v in d.enum_values]
            v = await self.app.push_screen_wait(PickerScreen(f"{d.name}", items, allow_fuzzy=False))
            if v is None:
                return
            ops.set_field_value(store, nid, d.id, v)
        elif d.kind is Kind.NODE_LINK:
            items = node_items(store, exclude={nid})
            v = await self.app.push_screen_wait(PickerScreen(f"Link {d.name} to…", items))
            if v is None:
                return
            ops.set_field_value(store, nid, d.id, v)
        elif d.kind is Kind.TEXT:
            new = await self.tapp.edit_text(current or "")
            if new is None or new == (current or ""):
                return
            ops.set_field_value(store, nid, d.id, new)
        elif d.kind is Kind.SPREADSHEET:
            from treenode.ui.screens.spreadsheet import SpreadsheetScreen
            await self.app.push_screen_wait(SpreadsheetScreen(nid, d.id))
            self.reload()
            self._select_field(d.id)
            return
        else:
            default = F.canonical_text(d.kind, current) if current is not None else ""
            if d.kind is Kind.DATETIME and current is not None:
                default = current.astimezone().strftime("%Y-%m-%d %H:%M")
            hint = {Kind.DATE: " (YYYY-MM-DD)", Kind.DATETIME: " (YYYY-MM-DD HH:MM)",
                    Kind.CURRENCY: " (amount [CODE])"}.get(d.kind, "")
            text = await self.ask(f"{d.name}{hint}:", default)
            if text is None:
                return
            if text.strip() == "":
                ops.clear_field_value(store, nid, d.id)
            else:
                ops.set_field_value(store, nid, d.id, text,
                                    default_currency=self.tapp.config["default_currency"])
        self.reload()
        self._select_field(d.id)

    def do_view_notes(self) -> None:
        from treenode.ui.screens.markdown import MarkdownScreen
        row = self.row
        if row is not None and row.kind == "field" and row.field is not None and row.field.kind is Kind.TEXT:
            self.app.push_screen(MarkdownScreen(self.node_id, field_def_id=row.field.id))
            return
        self.app.push_screen(MarkdownScreen(self.node_id))

    async def do_spreadsheet(self) -> None:
        from treenode.ui.screens.spreadsheet import SpreadsheetScreen
        row = self.row
        if row is not None and row.kind == "field" and row.field is not None and row.field.kind is Kind.SPREADSHEET:
            await self.app.push_screen_wait(SpreadsheetScreen(self.node_id, row.field.id))
            self.reload()
            self._select_field(row.field.id)
            return
        sheets = ops.spreadsheet_fields(self.store, self.node_id)
        if not sheets:
            self.flash("no spreadsheet fields on this node — press a to add one")
            return
        if len(sheets) == 1:
            field = sheets[0]
        else:
            vals = ops.node_values(self.store, self.node_id)
            items = [
                PickItem(d, d.name, note=vals[d.id].summary() if d.id in vals else "empty sheet")
                for d in sheets
            ]
            field = await self.app.push_screen_wait(
                PickerScreen("Open spreadsheet", items, allow_fuzzy=False)
            )
            if field is None:
                return
        await self.app.push_screen_wait(SpreadsheetScreen(self.node_id, field.id))
        self.reload()
        self._select_field(field.id)

    async def do_edit_notes(self) -> None:
        node = self.store.get("node", self.node_id)
        if node is None:
            raise NotFoundError("node not found")
        new = await self.tapp.edit_text(node["notes"])
        if new is not None and new != node["notes"]:
            ops.set_notes(self.store, self.node_id, new)
            self.reload()

    async def do_change_type(self) -> None:
        items = []
        for t in T.all_types(self.store):
            items.append(PickItem(t.id, t.name, " / ".join(x.name for x in T.type_chain(self.store, t.id))))
        items.sort(key=lambda i: i.path.casefold())
        tid = await self.app.push_screen_wait(PickerScreen("Change type", items))
        if tid is not None:
            ops.change_node_type(self.store, [self.node_id], tid)
            self.reload()

    def do_toggle_favourite(self) -> None:
        node = self.store.get("node", self.node_id)
        if node is None:
            raise NotFoundError("node not found")
        fav = not node.get("favourite")
        ops.set_node_favourite(self.store, self.node_id, fav)
        self.reload()
        self.flash("added to favourites" if fav else "removed from favourites")

    async def do_edit_tags(self) -> None:
        nid = self.node_id
        have = [r["tag"] for r in self.store.read(
            "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual' ORDER BY tag", (nid,))]
        default = " ".join("#" + t for t in have)
        words = ["#" + r["tag"] for r in self.store.read("SELECT DISTINCT tag FROM node_tag ORDER BY tag")]
        text = await self.ask("Manual tags:", default + (" " if default else ""), suggestions=words)
        if text is None:
            return
        want = [normalize_tag(t) for t in text.split()]
        with self.store.action("Edit tags"):
            ops.remove_manual_tags(self.store, [nid], [t for t in have if t not in want])
            ops.add_manual_tags(self.store, [nid], [t for t in want if t not in have])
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
        did = ops.add_field_def(self.store, "node", self.node_id, name, kind, **opts)
        self.reload()
        self._select_field(did)
        await self.edit_value(ops.get_field_def(self.store, did), None)

    def do_clear_value(self) -> None:
        row = self.row
        if row is not None and row.kind == "field" and row.field is not None:
            ops.clear_field_value(self.store, self.node_id, row.field.id)
            self.reload()

    async def do_delete_field(self) -> None:
        row = self.row
        if row is None or row.field is None:
            return
        if not row.field.is_adhoc:
            raise ValidationError("this field comes from the type — edit the type to remove it")
        if await self.confirm(f"Delete field {row.field.name!r} and its value?"):
            ops.delete_field_def(self.store, row.field.id)
            self.reload()

    def do_field_def(self) -> None:
        row = self.row
        if row is None or row.field is None:
            return
        from treenode.ui.screens.types import FieldDefScreen
        self.app.push_screen(FieldDefScreen(row.field.id))

    async def do_promote(self) -> None:
        row = self.row
        if row is None or row.field is None:
            return
        if not row.field.is_adhoc:
            raise ValidationError("only ad-hoc fields can be promoted")
        node = self.store.get("node", self.node_id)
        if node is None:
            raise NotFoundError("node not found")
        tid = node["type_id"]
        chain = T.type_chain(self.store, tid)
        items = [PickItem(t.id, t.name) for t in reversed(chain)]
        target = await self.app.push_screen_wait(PickerScreen(
            f"Promote {row.field.name!r} to type…", items, allow_fuzzy=False))
        if target is None:
            return
        did = ops.promote_field(self.store, row.field.id, target)
        self.reload()
        self._select_field(did)
        self.flash(f"{row.field.name!r} is now a field of {T.get_type(self.store, target).name}")

    async def do_move_field(self) -> None:
        row = self.row
        if row is None or row.field is None:
            return
        items = node_items(self.store, exclude={self.node_id})
        if not items:
            raise ValidationError("no other node to move this field to")
        dst = await self.app.push_screen_wait(
            PickerScreen(f"Move {row.field.name!r} to node…", items)
        )
        if dst is None:
            return
        ops.move_field_to_node(self.store, self.node_id, row.field.id, dst)
        self.reload()
        self.flash(f"moved {row.field.name!r} to {self.store.index.get(dst).name} (u to undo)")

    def do_follow_link(self) -> None:
        row = self.row
        if row is None or row.field is None or row.field.kind is not Kind.NODE_LINK or row.value is None:
            raise ValidationError("not a link field with a value")
        if not self.store.index.is_live(row.value):
            if row.value in self.store.index and self.store.index.is_in_inactive_branch(row.value):
                from treenode.core import versioning as _V
                bname = _V.inactive_branch_label(self.store, row.value) or "inactive"
                raise NotFoundError(f"linked node is in inactive branch {bname!r}")
            raise NotFoundError("linked node is not in the tree")
        self.tapp.goto_node(row.value)

    def do_open_url(self) -> None:
        from urllib.parse import urlsplit

        row = self.row
        if row is None or row.field is None or row.field.kind is not Kind.URL or not row.value:
            raise ValidationError("not a url field with a value")
        url = row.value.strip()
        scheme = urlsplit(url).scheme.lower()
        if scheme not in ("http", "https", "mailto", "ftp"):
            raise ValidationError(f"refusing to open unsupported URL scheme {scheme!r}")
        self.tapp.open_url(url)
        self.flash(f"opening {url}")

    def do_branches(self) -> None:
        from treenode.ui.screens.versioning import NodeBranchesScreen
        self.app.push_screen(NodeBranchesScreen(self.node_id))

    def do_snapshots(self) -> None:
        from treenode.ui.screens.versioning import NodeSnapshotsScreen
        self.app.push_screen(NodeSnapshotsScreen(self.node_id))

    def do_event_log(self) -> None:
        from treenode.ui.screens.lists import EventLogScreen
        self.app.push_screen(EventLogScreen(node_id=self.node_id))

    def do_undo(self) -> None:
        label = self.store.undo()
        self.flash(f"undid: {label}" if label else "nothing to undo")
        self.reload()

    def do_redo(self) -> None:
        label = self.store.redo()
        self.flash(f"redid: {label}" if label else "nothing to redo")
        self.reload()


async def edit_node_in_editor(screen: BaseScreen, node_id: int) -> bool:
    """Open name, tags, notes and text fields in $EDITOR; apply as one undo
    step. On a mistake, reopen the editor with the error on top (edits kept).
    Returns True if the node changed."""
    store = screen.store
    text = nodedoc.render(store, node_id)
    while True:
        new = await screen.tapp.edit_text(text, suffix=".txt")
        if new is None or new == text:
            screen.flash("no changes")
            return False
        try:
            store.sync()
            node_id = store.resolve_entity_id("node", node_id)
            changed = nodedoc.apply(store, node_id, nodedoc.parse(new))
        except ValidationError as e:
            kept = [ln for ln in new.splitlines() if not ln.startswith("# ERROR:")]
            text = "\n".join([f"# ERROR: {ln}" for ln in str(e).splitlines()] + kept) + "\n"
            continue
        screen.flash("saved (u to undo)" if changed else "no changes")
        return changed


async def edit_subtree_in_editor(screen: BaseScreen, node_id: int) -> bool:
    """Open the names and notes of node_id's whole subtree as one document in
    $EDITOR (core/subtreedoc.py); apply changes and new nodes as one undo
    step. On a mistake, reopen with the error on top (edits kept). Only what
    changed since opening is written. Returns True if anything changed."""
    store = screen.store
    base = subtreedoc.subtree_sections(store, node_id)
    text = subtreedoc.render_sections(base)
    while True:
        new = await screen.tapp.edit_text(text, suffix=".md")
        if new is None or new == text:
            screen.flash("no changes")
            return False
        try:
            store.sync()
            node_id = store.resolve_entity_id("node", node_id)
            changed = subtreedoc.apply(store, node_id, subtreedoc.parse(new), base)
        except ValidationError as e:
            kept = [ln for ln in new.splitlines() if not ln.startswith("# ERROR:")]
            text = "\n".join([f"# ERROR: {ln}" for ln in str(e).splitlines()] + kept) + "\n"
            continue
        screen.flash("saved (u to undo)" if changed else "no changes")
        return changed


def _local(ts: str) -> str:
    from datetime import datetime
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ts


__all__ = ["DetailsScreen", "webbrowser"]
