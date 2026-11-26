"""In-memory index of the node tree (structure + names).

Kept in sync by the Store on every row change, including undo/redo. Powers
path rendering, tree traversal, incremental search and pickers without
hitting SQLite for every keystroke (target: ~100k nodes)."""

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass


@dataclass(slots=True)
class Entry:
    id: int
    parent_id: int | None
    position: int
    name: str
    type_id: int
    deleted_at: str | None
    branch_id: int | None = None


_COLS = ("parent_id", "position", "name", "type_id", "deleted_at", "branch_id")


class NodeIndex:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self.entries: dict[int, Entry] = {}
        self._children: dict[int | None, list[int]] = {}
        self._dirty: set[int | None] = set()
        self.rebuild()

    # ---- maintenance -------------------------------------------------------

    def rebuild(self) -> None:
        self.entries.clear()
        self._children.clear()
        self._dirty.clear()
        for r in self._conn.execute(
            "SELECT id, parent_id, position, name, type_id, deleted_at, branch_id FROM node"
        ):
            e = Entry(r[0], r[1], r[2], r[3], r[4], r[5], r[6])
            self.entries[e.id] = e
            self._children.setdefault(e.parent_id, []).append(e.id)
        self._dirty.update(self._children)

    def on_insert(self, row: dict) -> None:
        e = Entry(row["id"], row["parent_id"], row["position"], row["name"],
                  row["type_id"], row["deleted_at"], row.get("branch_id"))
        self.entries[e.id] = e
        self._children.setdefault(e.parent_id, []).append(e.id)
        self._dirty.add(e.parent_id)

    def on_update(self, node_id: int, changes: dict) -> None:
        e = self.entries[node_id]
        if "parent_id" in changes and changes["parent_id"] != e.parent_id:
            self._children[e.parent_id].remove(node_id)
            self._children.setdefault(changes["parent_id"], []).append(node_id)
            self._dirty.add(changes["parent_id"])
        for col in _COLS:
            if col in changes:
                setattr(e, col, changes[col])
        if "position" in changes:
            self._dirty.add(e.parent_id)

    def on_delete(self, node_id: int) -> None:
        e = self.entries.pop(node_id)
        self._children[e.parent_id].remove(node_id)

    # ---- queries -----------------------------------------------------------

    def get(self, node_id: int) -> Entry:
        return self.entries[node_id]

    def __contains__(self, node_id: int) -> bool:
        return node_id in self.entries

    def _sorted(self, parent_id: int | None) -> list[int]:
        kids = self._children.get(parent_id)
        if kids is None:
            return []
        if parent_id in self._dirty:
            kids.sort(key=lambda i: self.entries[i].position)
            self._dirty.discard(parent_id)
        return kids

    def children(self, parent_id: int | None) -> list[int]:
        """Live children in sibling order (excludes trashed & inactive-branch nodes)."""
        return [i for i in self._sorted(parent_id)
                if self.entries[i].deleted_at is None
                and self.entries[i].branch_id is None
                and self.entries[i].position >= 0]

    def roots(self) -> list[int]:
        return self.children(None)

    def has_children(self, node_id: int) -> bool:
        return bool(self.children(node_id))

    def ancestors(self, node_id: int) -> list[int]:
        """Ancestors from the immediate parent up to the top level."""
        out = []
        p = self.entries[node_id].parent_id
        while p is not None:
            out.append(p)
            p = self.entries[p].parent_id
        return out

    def is_trashed(self, node_id: int) -> bool:
        i: int | None = node_id
        while i is not None:
            e = self.entries[i]
            if e.deleted_at is not None:
                return True
            i = e.parent_id
        return False

    def is_in_inactive_branch(self, node_id: int) -> bool:
        i: int | None = node_id
        while i is not None:
            e = self.entries[i]
            if e.branch_id is not None:
                return True
            i = e.parent_id
        return False

    def is_live(self, node_id: int) -> bool:
        return (
            node_id in self.entries
            and not self.is_trashed(node_id)
            and not self.is_in_inactive_branch(node_id)
        )

    def path(self, node_id: int, sep: str = "/") -> str:
        names = [self.entries[i].name for i in reversed(self.ancestors(node_id))]
        names.append(self.entries[node_id].name)
        return sep.join(names)

    def order_key(self, node_id: int) -> tuple[int, ...]:
        """Sort key giving pre-order tree order."""
        chain = [node_id, *self.ancestors(node_id)]
        return tuple(self.entries[i].position for i in reversed(chain))

    def walk(self, root: int | None = None, include_root: bool = False) -> Iterator[int]:
        """Pre-order traversal of live nodes below `root` (None = whole tree)."""
        if root is not None and include_root:
            yield root
        stack = list(reversed(self.children(root)))
        while stack:
            i = stack.pop()
            yield i
            stack.extend(reversed(self.children(i)))

    def descendants(self, node_id: int) -> list[int]:
        """All descendants (pre-order), regardless of trash state of node_id."""
        out = []
        stack = list(reversed(self._sorted(node_id)))
        while stack:
            i = stack.pop()
            out.append(i)
            stack.extend(reversed(self._sorted(i)))
        return out

    def topmost(self, ids: list[int] | set[int]) -> list[int]:
        """Drop ids that have an ancestor also in ids; return in tree order."""
        s = set(ids)
        out = [i for i in s if not any(a in s for a in self.ancestors(i))]
        out.sort(key=self.order_key)
        return out

    def search(self, text: str, root: int | None = None) -> list[int]:
        """Case-insensitive substring match on names, in tree order."""
        needle = text.casefold()
        if not needle:
            return []
        return [i for i in self.walk(root) if needle in self.entries[i].name.casefold()]

    def find(self, text: str, start: int | None, *, backwards: bool = False,
             include_start: bool = False, root: int | None = None) -> int | None:
        """Next name match after `start` in tree order (wrapping), or before
        it when backwards. One pass over the tree, stopping early when it can."""
        needle = text.casefold()
        if not needle:
            return None
        first = last = None
        before_start = None   # last match strictly before start
        passed = start is None
        for i in self.walk(root):
            if i == start:
                passed = True
                if include_start and needle in self.entries[i].name.casefold():
                    return i
                if not backwards:
                    continue
                if before_start is not None:
                    return before_start
                continue
            if needle in self.entries[i].name.casefold():
                if passed and not backwards:
                    return i
                if first is None:
                    first = i
                last = i
                if not passed:
                    before_start = i
        if backwards:
            return before_start if (before_start is not None and not passed) else last
        return first
