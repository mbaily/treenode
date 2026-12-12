"""TUI screens for node branches, node snapshots, whole-DB snapshots, and structured diffs."""

from __future__ import annotations

from typing import Any

from rich.text import Text

from treenode.core import versioning as V
from treenode.errors import ValidationError
from treenode.ui.keymap import LIST_KEYS
from treenode.ui.screens.lists import UNDO_KEYS, ListScreen, _when
from treenode.ui.screens.picker import PickItem, PickerScreen


class DiffScreen(ListScreen):
    KEYMAP = LIST_KEYS
    SCREEN_NAME = "diff"
    TITLE_TEXT = "Diff"
    HELP = "(j/k: scroll · g/G: top/bottom · q: back)"

    def __init__(self, title: str, lines: list[tuple[str, str]]):
        super().__init__()
        self.TITLE_TEXT = title
        self._lines = lines

    def empty_text(self) -> str:
        return "(no differences)"

    def load(self) -> list[tuple[Any, Text]]:
        return [(i, Text(text, style=style)) for i, (text, style) in enumerate(self._lines)]


class NodeBranchesScreen(ListScreen):
    KEYMAP = LIST_KEYS | UNDO_KEYS | {
        "switch": ["enter"],
        "add": ["a", "o"],
        "diff": ["d"],
        "promote": ["P"],
        "fork": ["F"],
        "rename": ["r"],
        "delete": ["x", "delete"],
        "snapshots": ["s"],
    }
    SCREEN_NAME = "branches"
    TITLE_TEXT = "Branches"
    HELP = "(enter: switch · a: new · d: diff · P: promote to main · F: fork copy · r: rename · x: delete · s: snapshots · q: back)"

    def __init__(self, node_id: int):
        super().__init__()
        self.node_id = node_id

    def empty_text(self) -> str:
        return "(only 'main' — press a to create a branch)"

    def reload(self, cursor: int | None = None) -> None:
        self.node_id = self.store.resolve_entity_id("node", self.node_id)
        if not self.store.index.is_live(self.node_id):
            self.dismiss(None)
            return
        name = self.store.index.get(self.node_id).name
        self.set_title(f"Branches — {name}   {self.HELP}")
        super().reload(cursor)

    def load(self) -> list[tuple[Any, Text]]:
        branches = V.list_branches(self.store, self.node_id)
        if not branches:
            return []
        out: list[tuple[Any, Text]] = []
        for b in branches:
            t = Text()
            if b.is_active:
                t.append("● ", style="bold green")
                t.append(b.name, style="bold cyan" if b.name != V.MAIN_BRANCH else "bold")
                t.append("  (active)", style="green")
            else:
                t.append("  ")
                t.append(b.name, style="bold")
            t.append(f"   {b.node_count} node(s)", style="dim")
            t.append(f"   updated {_when(b.updated_at)}", style="dim italic")
            out.append((b, t))
        return out

    def do_switch(self) -> None:
        b: V.BranchInfo | None = self.current
        if b is None:
            return
        if b.is_active:
            self.flash(f"already on {b.name!r}")
            return
        name = V.switch_branch(self.store, self.node_id, b.id)
        self.flash(f"switched to branch {name!r} (u to undo)")
        self.reload()

    async def do_add(self) -> None:
        name = await self.ask("New branch name:")
        if not name:
            return
        V.create_branch(self.store, self.node_id, name, switch=True)
        self.flash(f"created and switched to branch {name.strip()!r}")
        self.reload()

    async def do_diff(self) -> None:
        b: V.BranchInfo | None = self.current
        if b is None:
            return
        branches = V.list_branches(self.store, self.node_id)
        others = [x for x in branches if x.id != b.id]
        if not others:
            raise ValidationError("need at least two branches to diff")
        if b.name.casefold() != V.MAIN_BRANCH:
            # Default: compare main -> selected branch
            main = next((x for x in others if x.name.casefold() == V.MAIN_BRANCH), others[0])
            left, right = main, b
        elif len(others) == 1:
            left, right = b, others[0]
        else:
            pick = await self.app.push_screen_wait(PickerScreen(
                f"Compare {b.name!r} with…",
                [PickItem(x, x.name, note=f"{x.node_count} node(s)") for x in others],
                allow_fuzzy=False,
            ))
            if pick is None:
                return
            left, right = b, pick
        diff = V.diff_branches(self.store, self.node_id, left.id, right.id)
        lines = V.format_diff_lines(diff)
        self.app.push_screen(DiffScreen(f"Diff: {left.name} → {right.name}", lines))

    async def do_promote(self) -> None:
        b: V.BranchInfo | None = self.current
        if b is None:
            return
        if b.name.casefold() == V.MAIN_BRANCH:
            raise ValidationError("already on main")
        if not await self.confirm(f"Promote {b.name!r} to main? (old main will be snapshotted first)"):
            return
        V.promote_branch(self.store, b.id)
        self.flash(f"promoted {b.name!r} to main (old main saved as snapshot; u to undo)")
        self.reload()

    def do_fork(self) -> None:
        b: V.BranchInfo | None = self.current
        if b is None:
            return
        new_id = V.fork_branch_to_sibling(self.store, b.id)
        new_name = self.store.index.get(new_id).name
        self.flash(f"forked {b.name!r} to sibling node {new_name!r}")

    async def do_rename(self) -> None:
        b: V.BranchInfo | None = self.current
        if b is None:
            return
        new = await self.ask("Rename branch to:", b.name)
        if not new or new.strip() == b.name:
            return
        V.rename_branch(self.store, b.id, new)
        self.flash(f"renamed branch to {new.strip()!r}")
        self.reload()

    async def do_delete(self) -> None:
        b: V.BranchInfo | None = self.current
        if b is None:
            return
        if b.is_active:
            raise ValidationError("switch away from this branch before deleting it")
        if not await self.confirm(f"Delete branch {b.name!r} ({b.node_count} node(s))?"):
            return
        V.delete_branch(self.store, b.id)
        self.flash(f"deleted branch {b.name!r} (u to undo)")
        self.reload()

    def do_snapshots(self) -> None:
        self.app.push_screen(NodeSnapshotsScreen(self.node_id))


class NodeSnapshotsScreen(ListScreen):
    KEYMAP = LIST_KEYS | UNDO_KEYS | {
        "diff": ["enter", "d"],
        "add": ["a", "o"],
        "restore": ["R"],
        "restore_branch": ["b"],
        "restore_copy": ["c"],
        "delete": ["x", "delete"],
        "branches": ["B"],
    }
    SCREEN_NAME = "node_snapshots"
    TITLE_TEXT = "Node Snapshots"
    HELP = "(a: take · enter/d: diff · R: restore · b: restore to branch · c: restore copy · x: delete · B: branches · q: back)"

    def __init__(self, node_id: int):
        super().__init__()
        self.node_id = node_id

    def empty_text(self) -> str:
        return "(no snapshots for this node — press a to take one)"

    def reload(self, cursor: int | None = None) -> None:
        self.node_id = self.store.resolve_entity_id("node", self.node_id)
        if not self.store.index.is_live(self.node_id):
            self.dismiss(None)
            return
        name = self.store.index.get(self.node_id).name
        self.set_title(f"Snapshots — {name}   {self.HELP}")
        super().reload(cursor)

    def load(self) -> list[tuple[Any, Text]]:
        out: list[tuple[Any, Text]] = []
        for s in V.list_node_snapshots(self.store, self.node_id):
            t = Text.assemble((s.label, "bold"))
            t.append(f"   [⎇ {s.branch_name}]", style="cyan")
            t.append(f"   {s.node_count} node(s)", style="dim")
            t.append(f"   {_when(s.created_at)}", style="dim italic")
            out.append((s, t))
        return out

    async def do_add(self) -> None:
        label = await self.ask("Snapshot label (blank for timestamp):")
        if label is None:
            return
        V.create_node_snapshot(self.store, self.node_id, label)
        self.flash("snapshot saved")
        self.reload(0)

    def do_diff(self) -> None:
        s: V.SnapshotInfo | None = self.current
        if s is None:
            return
        diff = V.diff_node_snapshot(self.store, s.id)
        lines = V.format_diff_lines(diff)
        self.app.push_screen(DiffScreen(f"Diff: {s.label} → current", lines))

    async def do_restore(self) -> None:
        s: V.SnapshotInfo | None = self.current
        if s is None:
            return
        if not await self.confirm(f"Restore snapshot {s.label!r} in place? (u to undo)"):
            return
        V.restore_node_snapshot(self.store, s.id, mode="inplace")
        self.flash(f"restored {s.label!r} (u to undo)")
        self.reload()

    async def do_restore_branch(self) -> None:
        s: V.SnapshotInfo | None = self.current
        if s is None:
            return
        bname = await self.ask("New branch name:", f"snap-{s.id}")
        if not bname:
            return
        V.restore_node_snapshot(self.store, s.id, mode="branch", branch_name=bname)
        self.flash(f"restored {s.label!r} into branch {bname.strip()!r}")
        self.reload()

    def do_restore_copy(self) -> None:
        s: V.SnapshotInfo | None = self.current
        if s is None:
            return
        new_id = V.restore_node_snapshot(self.store, s.id, mode="copy")
        new_name = self.store.index.get(new_id).name
        self.flash(f"restored copy as sibling {new_name!r}")

    async def do_delete(self) -> None:
        s: V.SnapshotInfo | None = self.current
        if s is None:
            return
        if not await self.confirm(f"Delete snapshot {s.label!r}?"):
            return
        V.delete_node_snapshot(self.store, s.id)
        self.flash(f"deleted snapshot {s.label!r} (u to undo)")
        self.reload()

    def do_branches(self) -> None:
        self.app.push_screen(NodeBranchesScreen(self.node_id))


class DbSnapshotsScreen(ListScreen):
    KEYMAP = LIST_KEYS | UNDO_KEYS | {
        "diff": ["enter", "d"],
        "add": ["a", "o"],
        "restore": ["R"],
        "delete": ["x", "delete"],
    }
    SCREEN_NAME = "db_snapshots"
    TITLE_TEXT = "Database Snapshots"
    HELP = "(a: take DB snapshot · enter/d: diff · R: restore whole DB · x: delete · u/ctrl+r · q: back)"

    def empty_text(self) -> str:
        return "(no database snapshots — press a to take one)"

    def load(self) -> list[tuple[Any, Text]]:
        out: list[tuple[Any, Text]] = []
        for s in V.list_db_snapshots(self.store):
            kb = max(1, (s.size_bytes + 1023) // 1024)
            t = Text.assemble((s.label, "bold"))
            t.append(f"   {s.node_count} node(s)", style="dim")
            t.append(f"   ~{kb} KB", style="cyan")
            t.append(f"   {_when(s.created_at)}", style="dim italic")
            out.append((s, t))
        return out

    async def do_add(self) -> None:
        label = await self.ask("DB snapshot label (blank for timestamp):")
        if label is None:
            return
        V.create_db_snapshot(self.store, label)
        self.flash("database snapshot saved")
        self.reload(0)

    def do_diff(self) -> None:
        s: V.DbSnapshotInfo | None = self.current
        if s is None:
            return
        db_diff = V.diff_db_snapshot(self.store, s.id)
        lines: list[tuple[str, str]] = [
            (f"DB Snapshot: {db_diff.snapshot_label}  →  {db_diff.current_label}", "bold cyan"),
            (f"Summary:     {db_diff.summary()}", "dim"),
            ("", ""),
        ]
        if db_diff.types_added:
            lines.append(("Types added:   " + ", ".join(db_diff.types_added), "green"))
        if db_diff.types_removed:
            lines.append(("Types removed: " + ", ".join(db_diff.types_removed), "red"))
        if db_diff.types_added or db_diff.types_removed:
            lines.append(("", ""))
        lines.extend(V.format_diff_lines(db_diff.subtree_diff)[3:])
        self.app.push_screen(DiffScreen(f"DB Diff: {s.label} → current", lines))

    async def do_restore(self) -> None:
        s: V.DbSnapshotInfo | None = self.current
        if s is None:
            return
        if not await self.confirm(f"Restore ENTIRE database to {s.label!r}? (auto-snapshots current state first)"):
            return
        V.restore_db_snapshot(self.store, s.id, auto_snapshot=True)
        self.flash(f"restored DB snapshot {s.label!r} (safety snapshot saved; u to undo)")
        self.reload()

    async def do_delete(self) -> None:
        s: V.DbSnapshotInfo | None = self.current
        if s is None:
            return
        if not await self.confirm(f"Delete database snapshot {s.label!r}?"):
            return
        V.delete_db_snapshot(self.store, s.id)
        self.flash(f"deleted DB snapshot {s.label!r}")
        self.reload()
