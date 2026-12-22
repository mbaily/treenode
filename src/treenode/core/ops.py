"""All mutating operations (SPEC §5, §6, §11).

Public functions open a `store.action(...)` (one undo group). Private `_x`
helpers take a `Tx` and compose freely. The UI must only mutate through here.
"""

import json
from collections.abc import Iterable
from typing import Any

from treenode.core import fields as F
from treenode.core import typesys as T
from treenode.core.fields import FieldDef, Kind
from treenode.core.series import MAX_FILL, next_in_series
from treenode.core.store import Store, Tx, import_inventory
from treenode.core.tags import normalize_tag, parse_tags
from treenode.db.schema import ROOT_TYPE_ID
from treenode.errors import (MoveError, NameConflictError, NotFoundError, TypeInUseError,
                             ValidationError)

DEFAULT_CURRENCY = "AUD"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


# =============================================================================
# Sibling ordering helpers (shared by node and type tables)
# =============================================================================

def _sibling_ids(tx: Tx, table: str, parent_id: int | None) -> list[int]:
    extra = " AND deleted_at IS NULL AND branch_id IS NULL" if table == "node" else ""
    return [r["id"] for r in tx.read(
        f"SELECT id FROM {table} WHERE parent_id IS ? AND position >= 0{extra} ORDER BY position",
        (parent_id,))]


def _next_sibling(tx: Tx, row_id: int, table: str = "node") -> int | None:
    """The live sibling after row_id: a sync anchor for where a node was put.
    A plain index would land elsewhere once another writer adds or removes a
    sibling before the op reaches the server."""
    row = tx.get(table, row_id)
    assert row is not None
    return _next_in(_sibling_ids(tx, table, row["parent_id"]), row_id)


def _next_in(order: list[int], row_id: int) -> int | None:
    i = order.index(row_id)
    return order[i + 1] if i + 1 < len(order) else None


def _detach(tx: Tx, table: str, row_id: int) -> tuple[int | None, int]:
    """Take a row out of its sibling list (position -1) and close the gap."""
    row = tx.get(table, row_id)
    assert row is not None
    parent, pos = row["parent_id"], row["position"]
    tx.update(table, row_id, {"position": -1})
    for i, sid in enumerate(_sibling_ids(tx, table, parent)):
        tx.update(table, sid, {"position": i})
    return parent, pos


def _attach(tx: Tx, table: str, row_id: int, parent_id: int | None, index: int | None) -> int:
    """Insert a detached row into parent's sibling list at index (None = end)."""
    if index is None:
        # fast path (bulk imports): appending shifts nobody, so only count
        # Live siblings have contiguous positions 0..n-1 (detached rows and
        # trashed roots use -1), so MAX+1 is the count — and MAX on the
        # (parent_id, position) index is O(log n).
        where = "parent_id IS NULL" if parent_id is None else "parent_id = ?"
        if table == "node":
            where += " AND deleted_at IS NULL AND branch_id IS NULL"
        args = () if parent_id is None else (parent_id,)
        top = tx.scalar(f"SELECT MAX(position) FROM {table} WHERE {where}", args)
        n = 0 if top is None or top < 0 else top + 1
        tx.update(table, row_id, {"parent_id": parent_id, "position": n}, always=("parent_id",))
        return n
    sibs = [s for s in _sibling_ids(tx, table, parent_id) if s != row_id]
    if index is None or index > len(sibs):
        index = len(sibs)
    index = max(index, 0)
    for i in range(len(sibs) - 1, index - 1, -1):
        tx.update(table, sibs[i], {"position": i + 1})
    changes: dict[str, Any] = {"parent_id": parent_id, "position": index}
    tx.update(table, row_id, changes, always=("parent_id",))
    return index


def _next_position(tx: Tx, table: str, parent_id: int | None) -> int:
    return len(_sibling_ids(tx, table, parent_id))


# =============================================================================
# Nodes
# =============================================================================

def _node(tx: Tx, node_id: int) -> dict:
    row = tx.get("node", node_id)
    if row is None:
        raise NotFoundError(f"node {node_id} not found")
    return row


def _require_live(tx: Tx, node_id: int) -> None:
    if not tx.index.is_live(node_id):
        raise NotFoundError(f"node {node_id} is not in the tree")


def _require_all_live(tx: Tx, ids: Iterable[int]) -> None:
    """Ids may be stale (another session deleted them): fail cleanly."""
    for i in ids:
        _require_live(tx, i)


def _check_name(name: str) -> str:
    if not name.strip():
        raise ValidationError("name cannot be empty")
    if "\n" in name:
        raise ValidationError("name must be a single line")
    return name


def _touch(tx: Tx, node_id: int) -> None:
    tx.update("node", node_id, {"modified_at": tx.now})


def create_node(store: Store, name: str, parent_id: int | None = None,
                position: int | None = None, type_id: int | None = None,
                notes: str = "") -> int:
    """type_id None: the parent's type decides (its "new children are"
    setting), else plain Node."""
    with store.action(f"Create {name!r}") as tx:
        if parent_id is not None:
            parent_id, = store.resolve_node_ids([parent_id])
        nid = _create_node(tx, name, parent_id, position, type_id, notes)
        payload: dict[str, Any] = {
            "name": name, "parent_id": parent_id, "position": position,
            # Freeze the chosen child type even if the parent default changes before replay.
            "type_id": tx.index.get(nid).type_id if parent_id is not None else type_id,
            "notes": notes, "temp_id": nid,
        }
        if position is not None:
            payload["before_id"] = _next_sibling(tx, nid)
        tx.emit_sync("node.create", payload)
        return nid


def _create_node(tx: Tx, name: str, parent_id: int | None, position: int | None,
                 type_id: int | None, notes: str = "", *,
                 apply_defaults: bool = True) -> int:
    _check_name(name)
    if parent_id is not None:
        _require_live(tx, parent_id)
    if type_id is None:
        type_id = default_child_type(tx, parent_id)
    T.get_type(tx, type_id)
    nid = tx.insert("node", {
        "parent_id": parent_id, "position": -1, "type_id": type_id, "name": name,
        "notes": notes, "created_at": tx.now, "modified_at": tx.now,
    })
    _attach(tx, "node", nid, parent_id, position)
    _reconcile_fields(tx, nid, defaults_for=None if apply_defaults else frozenset())
    _recompute_parsed_tags(tx, nid)
    return nid


def default_child_type(db: Store | Tx, parent_id: int | None) -> int:
    """The type a new node under parent_id gets when none is chosen."""
    if parent_id is None:
        return ROOT_TYPE_ID
    row = db.read_one("SELECT type_id FROM node WHERE id = ?", (parent_id,))
    if row is None:
        return ROOT_TYPE_ID
    return T.effective_child_type(db, row["type_id"]) or ROOT_TYPE_ID


def rename_node(store: Store, node_id: int, name: str) -> None:
    with store.action(f"Rename to {name!r}") as tx:
        node_id, = store.resolve_node_ids([node_id])
        _check_name(name)
        _require_live(tx, node_id)
        if tx.update("node", node_id, {"name": name}):
            _touch(tx, node_id)
            _recompute_parsed_tags(tx, node_id)
            tx.emit_sync("node.rename", {"node_id": node_id, "name": name})


def set_node_favourite(store: Store, node_id: int, favourite: bool) -> None:
    with store.action("Set node favourite") as tx:
        node_id, = store.resolve_node_ids([node_id])
        _require_live(tx, node_id)
        if tx.update("node", node_id, {"favourite": int(favourite)}):
            tx.emit_sync("node.set_favourite", {"node_id": node_id, "favourite": favourite})


def set_notes(store: Store, node_id: int, notes: str) -> None:
    notes = notes.replace("\r\n", "\n")
    with store.action("Edit notes") as tx:
        node_id, = store.resolve_node_ids([node_id])
        _require_live(tx, node_id)
        if tx.update("node", node_id, {"notes": notes}):
            _touch(tx, node_id)
            _recompute_parsed_tags(tx, node_id)
            tx.emit_sync("node.set_notes", {"node_id": node_id, "notes": notes})


def set_expanded(store: Store, node_id: int, expanded: bool) -> None:
    """Fold state: persisted but deliberately not undoable."""
    store.set_untracked("node", node_id, {"expanded": int(expanded)})


def move_nodes(store: Store, ids: Iterable[int], parent_id: int | None,
               position: int | None = None, *, touch: bool = True) -> list[int]:
    """Bulk move: topmost of `ids` (in tree order) become consecutive children
    of parent_id starting at `position` (index among parent's current
    children; None = end). Returns the moved ids."""
    ids = list(ids)
    with store.action(f"Move {_plural(len(ids), 'node')}") as tx:
        for i in ids:
            _require_live(tx, i)
        roots = tx.index.topmost(ids)
        if parent_id is not None:
            _require_live(tx, parent_id)
            blocked = {parent_id, *tx.index.ancestors(parent_id)}
            if any(r in blocked for r in roots):
                raise MoveError("cannot move a node into itself or its own descendant")
        current = _sibling_ids(tx, "node", parent_id)
        anchor = None
        if position is not None:
            anchor = next((s for s in current[position:] if s not in roots), None)
        for r in roots:
            _detach(tx, "node", r)
        index = None
        if anchor is not None:
            index = tx.get("node", anchor)["position"]  # type: ignore[index]
        for k, r in enumerate(roots):
            at = _attach(tx, "node", r, parent_id, None if index is None else index + k)
            if index is None:
                index = at - k
            if touch:
                _touch(tx, r)
        if roots:
            payload: dict[str, Any] = {"ids": roots, "parent_id": parent_id, "position": position}
            if position is not None:
                payload["before_id"] = _next_sibling(tx, roots[-1])
            tx.emit_sync("node.move", payload)
        return roots


def _emit_shift(tx: Tx, moved: list[int], delta: int) -> None:
    tx.emit_sync("node.shift", {
        "ids": moved, "delta": delta,
        "parent_ids": [_node(tx, r)["parent_id"] for r in moved],
        "before_ids": [_next_sibling(tx, r) for r in moved],
    })


def shift_node(store: Store, node_id: int, delta: int) -> bool:
    """Move a node up (delta<0) or down among its siblings. False if at edge."""
    with store.action("Move up" if delta < 0 else "Move down") as tx:
        _require_live(tx, node_id)
        row = _node(tx, node_id)
        sibs = _sibling_ids(tx, "node", row["parent_id"])
        i = sibs.index(node_id)
        j = max(0, min(len(sibs) - 1, i + delta))
        if i == j:
            return False
        _detach(tx, "node", node_id)
        _attach(tx, "node", node_id, row["parent_id"], j)
        _emit_shift(tx, [node_id], delta)
        return True


def indent_nodes(store: Store, ids: Iterable[int]) -> None:
    """Each topmost node becomes the last child of its previous sibling."""
    ids = list(ids)
    with store.action(f"Indent {_plural(len(ids), 'node')}") as tx:
        ids = store.resolve_node_ids(ids)
        _require_all_live(tx, ids)
        moved: list[int] = []
        for r in tx.index.topmost(ids):
            row = _node(tx, r)
            sibs = _sibling_ids(tx, "node", row["parent_id"])
            i = sibs.index(r)
            if i == 0:
                continue
            new_parent = sibs[i - 1]
            _detach(tx, "node", r)
            _attach(tx, "node", r, new_parent, None)
            tx.update("node", new_parent, {"expanded": 1})
            moved.append(r)
        if moved:
            # The chosen parents: the server's previous sibling may differ.
            tx.emit_sync("node.indent", {
                "ids": moved, "parent_ids": [_node(tx, r)["parent_id"] for r in moved],
            })


def outdent_nodes(store: Store, ids: Iterable[int]) -> None:
    """Each topmost node becomes the sibling directly after its parent."""
    ids = list(ids)
    with store.action(f"Outdent {_plural(len(ids), 'node')}") as tx:
        ids = store.resolve_node_ids(ids)
        _require_all_live(tx, ids)
        moved: list[int] = []
        for r in reversed(tx.index.topmost(ids)):
            row = _node(tx, r)
            if row["parent_id"] is None:
                continue
            parent = _node(tx, row["parent_id"])
            _detach(tx, "node", r)
            _attach(tx, "node", r, parent["parent_id"], parent["position"] + 1)
            moved.append(r)
        if moved:
            moved.reverse()
            # Where each node went: "after its parent" is re-resolved on the
            # server, where the parent may have changed since.
            tx.emit_sync("node.outdent", {
                "ids": moved,
                "parent_ids": [_node(tx, r)["parent_id"] for r in moved],
                "before_ids": [_next_sibling(tx, r) for r in moved],
            })


def sort_children(store: Store, parent_id: int | None, key: str = "name",
                  descending: bool = False) -> None:
    """Reorder parent's children by name|type|created|modified|<field name>."""
    with store.action(f"Sort by {key}") as tx:
        if parent_id is not None:
            _require_live(tx, parent_id)
        kids = _sibling_ids(tx, "node", parent_id)
        rows = {k: _node(tx, k) for k in kids}

        folded = key.casefold()

        def sort_key(nid: int) -> tuple:
            r = rows[nid]
            match key:
                case "name":
                    return (0, r["name"].casefold())
                case "type":
                    return (0, T.get_type(tx, r["type_id"]).name.casefold(), r["name"].casefold())
                case "created":
                    return (0, r["created_at"])
                case "modified":
                    return (0, r["modified_at"])
            values = tx.read(
                "SELECT fd.name, fv.value_num, fv.value_text FROM field_value fv "
                "JOIN field_def fd ON fd.id = fv.field_def_id WHERE fv.node_id = ?", (nid,))
            v = next((v for v in values if v["name"].casefold() == folded), None)
            if v is None:
                return (1,)  # missing values last in either direction
            if v["value_num"] is not None:
                return (0, 0, v["value_num"])
            return (0, 1, v["value_text"].casefold())

        keys = {k: sort_key(k) for k in kids}
        present = sorted((k for k in kids if keys[k][0] == 0), key=keys.__getitem__,
                         reverse=descending)
        missing = [k for k in kids if keys[k][0] == 1]
        for i, k in enumerate(present + missing):
            tx.update("node", k, {"position": i})
        if kids:
            tx.emit_sync("node.sort", {"parent_id": parent_id, "key": key, "descending": descending})


# ---- trash ------------------------------------------------------------------

def trash_nodes(store: Store, ids: Iterable[int]) -> int | None:
    """Soft-delete. Returns the trash batch id (None if nothing to do)."""
    ids = list(ids)
    with store.action(f"Delete {_plural(len(ids), 'node')}") as tx:
        ids = store.resolve_node_ids(ids)
        for i in ids:
            _require_live(tx, i)
        roots = tx.index.topmost(ids)
        if not roots:
            return None
        batch = (tx.scalar("SELECT MAX(deleted_batch) FROM node") or 0) + 1
        # positions before any detaching, so restoring the batch in
        # ascending order rebuilds the original sibling order
        orig = {r: _node(tx, r)["position"] for r in roots}
        for r in roots:
            parent, _ = _detach(tx, "node", r)
            pos = orig[r]
            tx.update("node", r, {
                "deleted_at": tx.now, "deleted_batch": batch, "orig_parent_id": parent,
                "orig_position": pos, "parent_id": None,
            })
        tx.emit_sync("node.trash", {"ids": roots})
        return batch


def trash_items(store: Store) -> list[dict]:
    """Trashed subtree roots, newest batch first."""
    return store.read(
        "SELECT * FROM node WHERE deleted_at IS NOT NULL AND branch_id IS NULL "
        "ORDER BY deleted_batch DESC, orig_position")


def restore_nodes(store: Store, ids: Iterable[int]) -> list[int]:
    """Restore trashed roots to their original place (or top level if the
    original parent is gone/trashed). Returns ids restored to top level instead."""
    ids = list(ids)
    fallback = []
    with store.action(f"Restore {_plural(len(ids), 'node')}") as tx:
        rows = sorted((_node(tx, i) for i in ids), key=lambda r: r["orig_position"] or 0)
        restored: list[int] = []
        for r in rows:
            if r["deleted_at"] is None:
                continue
            parent = r["orig_parent_id"]
            if parent is not None and not tx.index.is_live(parent):
                parent = None
                fallback.append(r["id"])
            tx.update("node", r["id"], {"deleted_at": None, "deleted_batch": None,
                                        "orig_parent_id": None, "orig_position": None})
            _attach(tx, "node", r["id"], parent, r["orig_position"] if parent == r["orig_parent_id"] else None)
            restored.append(r["id"])
        if restored:
            tx.emit_sync("node.restore", {"ids": restored})
    return fallback


def restore_batch(store: Store, batch: int) -> list[int]:
    ids = [r["id"] for r in store.read("SELECT id FROM node WHERE deleted_batch = ?", (batch,))]
    return restore_nodes(store, ids)


def restore_nodes_to(store: Store, ids: Iterable[int], parent_id: int | None,
                     position: int | None = None) -> list[int]:
    """Restore trashed roots directly to `parent_id` at `position` (one undoable
    action). Preserves node IDs, links, bookmarks, and subtrees; removes them
    from trash. Returns restored root IDs."""
    ids = list(ids)
    with store.action(f"Paste {_plural(len(ids), 'node')}") as tx:
        if parent_id is not None:
            _require_live(tx, parent_id)
        rows = []
        for i in ids:
            r = tx.get("node", i)
            if r is not None and r["deleted_at"] is not None and r["branch_id"] is None:
                rows.append(r)
        if not rows:
            return []
        restored: list[int] = []
        pos = None if position is None else max(position, 0)
        for r in rows:
            tx.update("node", r["id"], {"deleted_at": None, "deleted_batch": None,
                                        "orig_parent_id": None, "orig_position": None})
            _attach(tx, "node", r["id"], parent_id, pos)
            if pos is not None:
                pos += 1
            restored.append(r["id"])
        payload: dict[str, Any] = {"ids": restored, "parent_id": parent_id, "position": position}
        if position is not None and restored:
            payload["before_id"] = _next_sibling(tx, restored[-1])
        tx.emit_sync("node.restore_to", payload)
        return restored


def purge_nodes(store: Store, ids: Iterable[int]) -> None:
    """Hard-delete trashed roots and their subtrees (undoable)."""
    from treenode.core.versioning import hard_delete_subtrees
    ids = list(ids)
    with store.action(f"Purge {_plural(len(ids), 'node')}") as tx:
        for r in ids:
            row = _node(tx, r)
            if row["deleted_at"] is None:
                raise ValidationError("only trashed nodes can be purged")
        hard_delete_subtrees(tx, ids)
        if ids:
            tx.emit_sync("node.purge", {"ids": ids})


def empty_trash(store: Store) -> int:
    ids = [r["id"] for r in trash_items(store)]
    if ids:
        purge_nodes(store, ids)
    return len(ids)


def _hard_delete(tx: Tx, nid: int) -> None:
    for t in tx.read("SELECT * FROM node_tag WHERE node_id = ?", (nid,)):
        tx.delete("node_tag", t)
    for v in tx.read("SELECT * FROM field_value WHERE node_id = ?", (nid,)):
        tx.delete("field_value", v)
    for d in tx.read("SELECT id FROM field_def WHERE owner_kind = 'node' AND owner_id = ?", (nid,)):
        tx.delete("field_def", d["id"])
    for b in tx.read("SELECT id FROM bookmark WHERE node_id = ?", (nid,)):
        tx.delete("bookmark", b["id"])
    tx.delete("node", nid)


# ---- clone ------------------------------------------------------------------

def clone_nodes(store: Store, ids: Iterable[int], parent_id: int | None,
                position: int | None = None, deep: bool = True, *,
                node_ids_out: list[int] | None = None,
                def_ids_out: list[int] | None = None) -> list[int]:
    """Copy topmost nodes (and subtrees if deep) under parent_id. Returns new root ids."""
    ids = list(ids)
    with store.action(f"Clone {_plural(len(ids), 'node')}") as tx:
        if parent_id is not None:
            _require_live(tx, parent_id)
        _require_all_live(tx, ids)
        roots = tx.index.topmost(ids)
        # Snapshot structure first: the target may lie inside a source subtree.
        kids: dict[int, list[int]] = {}
        if deep:
            stack = list(roots)
            while stack:
                n = stack.pop()
                kids[n] = list(tx.index.children(n))
                stack.extend(kids[n])
        base_pos = None if position is None else max(position, 0)
        start = len(tx.ops)
        all_nodes: list[int] = node_ids_out if node_ids_out is not None else []
        all_defs: list[int] = def_ids_out if def_ids_out is not None else []
        out = []
        for k, r in enumerate(roots):
            pos = None if base_pos is None else base_pos + k
            out.append(_clone_tree(tx, r, kids, parent_id, pos,
                                   node_ids_out=all_nodes, def_ids_out=all_defs))
        if out:
            _, clone_digest = import_inventory(tx, start)
            tx.emit_sync("node.clone", {
                "ids": roots, "parent_id": parent_id, "position": position,
                **({"before_id": _next_sibling(tx, out[-1])} if position is not None else {}),
                "deep": deep, "temp_ids": out,
                "temp_node_ids": list(all_nodes),
                "temp_def_ids": list(all_defs),
                "clone_digest": clone_digest,
            })
        return out


def _completed_status(
    db: Store | Tx,
    node_id: int,
    type_cache: dict[int, list[FieldDef]],
) -> bool | None:
    """Return True if node has a `completed` checkbox/boolean field set to true
    or cancelled, False if it has one that is false/unset, or None if it has no
    such field."""
    row = db.read_one("SELECT type_id FROM node WHERE id = ?", (node_id,))
    if row is None:
        return None
    tid = row["type_id"]
    if tid in type_cache:
        tdefs = type_cache[tid]
    else:
        tdefs = [
            d for d in T.effective_type_fields(db, tid)
            if d.kind in F.YES_NO_KINDS and d.name.casefold() == "completed"
        ]
        type_cache[tid] = tdefs
    adhoc = [
        FieldDef.from_row(r) for r in db.read(
            "SELECT * FROM field_def WHERE owner_kind = 'node' AND owner_id = ? "
            "AND kind IN ('checkbox', 'boolean') ORDER BY position, id",
            (node_id,),
        )
        if r["name"].casefold() == "completed"
    ]
    defs = tdefs + adhoc
    if not defs:
        return None
    raw = {
        r["field_def_id"]: r["value_text"]
        for r in db.read(
            f"SELECT field_def_id, value_text FROM field_value WHERE node_id = ? "
            f"AND field_def_id IN ({','.join('?' * len(defs))})",
            (node_id, *[d.id for d in defs]),
        )
    }
    for d in defs:
        v = raw.get(d.id)
        if v == "true" or v == F.CANCELLED:
            return True
    return False


CARRY_MODES = ("copy", "move")


def plan_carry_uncompleted(
    db: Store | Tx,
    source_id: int,
) -> tuple[list[int], dict[int, list[int]]]:
    """Plan which descendants of `source_id` carry over as uncompleted (copy mode).

    Starts from the direct children of `source_id`:
    - Nodes with a `completed` checkbox/boolean field set to true or cancelled
      are skipped along with their entire subtree (uncompleted children of
      completed parents are excluded).
    - Nodes with an uncompleted (false/unset) `completed` field are kept, and
      their children are filtered recursively.
    - Plain nodes without a `completed` field are kept only if at least one
      descendant is kept (empty containers are pruned).

    Returns `(root_child_ids, kids_map)` in sibling order.
    """
    if not db.index.is_live(source_id):
        return [], {}
    type_cache: dict[int, list[FieldDef]] = {}
    cand_kids: dict[int, list[int]] = {}
    is_uncompleted: dict[int, bool] = {}
    order: list[int] = []
    top_cands: list[int] = []
    stack: list[tuple[int, int | None]] = [
        (c, None) for c in reversed(db.index.children(source_id))
    ]
    while stack:
        nid, par = stack.pop()
        st = _completed_status(db, nid, type_cache)
        if st is True:
            continue
        is_uncompleted[nid] = (st is False)
        order.append(nid)
        if par is None:
            top_cands.append(nid)
        else:
            cand_kids.setdefault(par, []).append(nid)
        for c in reversed(db.index.children(nid)):
            stack.append((c, nid))

    keep: set[int] = set()
    kids: dict[int, list[int]] = {}
    for nid in reversed(order):
        kept_kids = [c for c in cand_kids.get(nid, ()) if c in keep]
        if is_uncompleted[nid] or kept_kids:
            keep.add(nid)
            if kept_kids:
                kids[nid] = kept_kids
    roots = [c for c in top_cands if c in keep]
    return roots, kids


def plan_carry_move(
    db: Store | Tx,
    source_id: int,
) -> tuple[list[int], dict[int, list[int]], set[int]]:
    """Plan which descendants of `source_id` carry over in `"move"` mode.

    Starts from the direct children of `source_id`:
    - Nodes with a `completed` checkbox/boolean field set to true or cancelled
      are skipped along with their entire subtree.
    - Nodes with an uncompleted (false/unset) `completed` field move whole
      (with all live descendants intact, avoiding duplicate uncompleted tasks).
    - Plain nodes without a `completed` field:
      - Pruned if no descendant is carried.
      - Moved whole if every direct child moves whole (no empty shell left).
      - Split (cloned into destination, kept children carried into the clone)
        when mixed with completed/pruned siblings.

    Returns `(roots, split_kids, move_whole)` in sibling order.
    """
    if not db.index.is_live(source_id):
        return [], {}, set()
    type_cache: dict[int, list[FieldDef]] = {}
    cand_kids: dict[int, list[int]] = {}
    is_uncompleted: dict[int, bool] = {}
    all_child_count: dict[int, int] = {}
    order: list[int] = []
    top_cands: list[int] = []
    stack: list[tuple[int, int | None]] = [
        (c, None) for c in reversed(db.index.children(source_id))
    ]
    while stack:
        nid, par = stack.pop()
        st = _completed_status(db, nid, type_cache)
        if st is True:
            continue
        order.append(nid)
        if par is None:
            top_cands.append(nid)
        else:
            cand_kids.setdefault(par, []).append(nid)
        if st is False:
            is_uncompleted[nid] = True
            continue
        is_uncompleted[nid] = False
        children = db.index.children(nid)
        all_child_count[nid] = len(children)
        for c in reversed(children):
            stack.append((c, nid))

    keep: set[int] = set()
    move_whole: set[int] = set()
    split_kids: dict[int, list[int]] = {}
    for nid in reversed(order):
        if is_uncompleted[nid]:
            keep.add(nid)
            move_whole.add(nid)
            continue
        kept_kids = [c for c in cand_kids.get(nid, ()) if c in keep]
        if not kept_kids:
            continue
        keep.add(nid)
        if len(kept_kids) == all_child_count[nid] and all(c in move_whole for c in kept_kids):
            move_whole.add(nid)
        else:
            split_kids[nid] = kept_kids
    roots = [c for c in top_cands if c in keep]
    return roots, split_kids, move_whole


def carry_uncompleted_preview(
    db: Store | Tx,
    source_id: int,
    *,
    mode: str = "copy",
) -> list[tuple[int, int, str]]:
    """Pre-order list of `(node_id, depth, name)` that would carry over from `source_id`."""
    if mode not in CARRY_MODES:
        raise ValidationError(f"invalid carry_mode: {mode!r}")
    if mode == "move":
        roots, split_kids, move_whole = plan_carry_move(db, source_id)
        out: list[tuple[int, int, str]] = []
        stack_m: list[tuple[int, int, bool]] = [(r, 0, r in move_whole) for r in reversed(roots)]
        while stack_m:
            nid, depth, whole = stack_m.pop()
            out.append((nid, depth, db.index.get(nid).name))
            if whole:
                for c in reversed(db.index.children(nid)):
                    stack_m.append((c, depth + 1, True))
            else:
                for c in reversed(split_kids.get(nid, ())):
                    stack_m.append((c, depth + 1, c in move_whole))
        return out
    roots, kids = plan_carry_uncompleted(db, source_id)
    out = []
    stack: list[tuple[int, int]] = [(r, 0) for r in reversed(roots)]
    while stack:
        nid, depth = stack.pop()
        out.append((nid, depth, db.index.get(nid).name))
        for c in reversed(kids.get(nid, ())):
            stack.append((c, depth + 1))
    return out


def _carry_uncompleted(
    tx: Tx,
    source_id: int,
    dest_id: int,
    *,
    mode: str = "copy",
    node_ids_out: list[int] | None = None,
    def_ids_out: list[int] | None = None,
) -> list[int]:
    """Carry uncompleted children of `source_id` into `dest_id` (copy or move).
    Returns top-level carried ids under `dest_id`."""
    if mode not in CARRY_MODES:
        raise ValidationError(f"invalid carry_mode: {mode!r}")
    if mode == "move":
        roots, split_kids, move_whole = plan_carry_move(tx, source_id)
        if not roots:
            return []
        blocked = {dest_id, *tx.index.ancestors(dest_id)}
        out: list[int] = []
        stack: list[tuple[int, int, bool]] = [(r, dest_id, True) for r in reversed(roots)]
        while stack:
            src_id, par_id, is_root = stack.pop()
            if src_id in move_whole:
                if src_id in blocked:
                    continue
                _detach(tx, "node", src_id)
                _attach(tx, "node", src_id, par_id, None)
                _touch(tx, src_id)
                nid = src_id
            else:
                nid = _clone_one(tx, src_id, par_id, None, def_ids_out=def_ids_out)
                if node_ids_out is not None:
                    node_ids_out.append(nid)
                for c in reversed(split_kids.get(src_id, ())):
                    stack.append((c, nid, False))
            if is_root:
                out.append(nid)
        if out:
            tx.update("node", dest_id, {"expanded": 1})
        return out
    roots, kids = plan_carry_uncompleted(tx, source_id)
    if not roots:
        return []
    out = []
    for r in roots:
        out.append(_clone_tree(tx, r, kids, dest_id, None,
                               node_ids_out=node_ids_out, def_ids_out=def_ids_out))
    tx.update("node", dest_id, {"expanded": 1})
    return out


def fill_series(
    store: Store,
    ids: Iterable[int],
    names: list[str] | None = None,
    *,
    carry_uncompleted: bool = False,
    carry_mode: str = "copy",
) -> list[int]:
    """Add siblings just below the last of ids (tree order): by default one
    whose name continues the pattern in their names (core/series.py), or the
    given names in order (the fill preview: stepped, today, up to today). Each
    new node gets the last node's type and manual tags; one undo step.
    When `carry_uncompleted=True`, carries uncompleted children of `ids[-1]`
    into the last created node according to `carry_mode` (`"copy"` or `"move"`).
    Returns the new series node ids."""
    ids = list(ids)
    if not ids:
        raise ValidationError("nothing selected")
    if carry_mode not in CARRY_MODES:
        raise ValidationError(f"invalid carry_mode: {carry_mode!r}")
    with store.action("Fill series") as tx:
        ids = store.resolve_node_ids(ids)
        _require_all_live(tx, ids)
        if names is None:
            src = [_node(tx, i)["name"] for i in ids]
            name = next_in_series(src)
            if name is None:
                raise ValidationError(f"no series pattern in {src[-1]!r}")
            names = [name]
        if not names:
            raise ValidationError("nothing to add")
        if len(names) > MAX_FILL:
            raise ValidationError(f"at most {MAX_FILL} nodes per fill")
        last = _node(tx, ids[-1])
        tags = [t["tag"] for t in tx.read(
            "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual'", (ids[-1],))]
        pos = last["position"] + 1
        start = len(tx.ops)
        created = _create_series(tx, names, last["parent_id"], pos, last["type_id"], tags)
        c_nodes: list[int] = []
        c_defs: list[int] = []
        if carry_uncompleted:
            _carry_uncompleted(
                tx, ids[-1], created[-1], mode=carry_mode,
                node_ids_out=c_nodes, def_ids_out=c_defs,
            )
        payload: dict[str, Any] = {
            "names": names, "parent_id": last["parent_id"], "position": pos,
            "type_id": last["type_id"], "tags": tags, "temp_ids": created,
            "before_id": _next_sibling(tx, created[-1]),
        }
        if carry_uncompleted:
            _, carry_digest = import_inventory(tx, start)
            payload["carry_from_id"] = ids[-1]
            payload["carry_mode"] = carry_mode
            payload["carry_temp_ids"] = c_nodes
            payload["carry_def_temp_ids"] = c_defs
            payload["carry_digest"] = carry_digest
        tx.emit_sync("node.fill_series", payload)
        return created


def _create_series(tx: Tx, names: list[str], parent_id: int | None, position: int,
                   type_id: int | None, tags: list[str]) -> list[int]:
    out = []
    for i, name in enumerate(names):
        nid = _create_node(tx, name, parent_id, position + i, type_id)
        for tag in tags:
            tx.insert("node_tag", {"node_id": nid, "tag": tag, "source": "manual"})
        out.append(nid)
    return out


def create_series(
    store: Store,
    names: list[str],
    parent_id: int | None,
    position: int | None,
    type_id: int | None,
    tags: list[str],
    *,
    carry_from_id: int | None = None,
    carry_mode: str = "copy",
    carried_nodes: list[int] | None = None,
    carried_defs: list[int] | None = None,
) -> list[int]:
    """Siblings named `names` at position (end if None), with a type and
    manual tags, as one undo step (sync op node.fill_series). When
    `carry_from_id` is given and live, carries its uncompleted children into
    the last created sibling according to `carry_mode` (`"copy"` or `"move"`)."""
    if not names:
        raise ValidationError("nothing to add")
    if len(names) > MAX_FILL:
        raise ValidationError(f"at most {MAX_FILL} nodes per fill")
    if carry_mode not in CARRY_MODES:
        raise ValidationError(f"invalid carry_mode: {carry_mode!r}")
    with store.action("Fill series") as tx:
        if parent_id is not None:
            _require_live(tx, parent_id)
        if position is None:
            position = len(_sibling_ids(tx, "node", parent_id))
        created = _create_series(tx, names, parent_id, position, type_id, tags)
        c_nodes: list[int] = carried_nodes if carried_nodes is not None else []
        c_defs: list[int] = carried_defs if carried_defs is not None else []
        if carry_from_id is not None and tx.index.is_live(carry_from_id):
            _carry_uncompleted(
                tx, carry_from_id, created[-1], mode=carry_mode,
                node_ids_out=c_nodes, def_ids_out=c_defs,
            )
        payload: dict[str, Any] = {
            "names": names, "parent_id": parent_id, "position": position,
            "type_id": type_id, "tags": tags, "temp_ids": created,
            "before_id": _next_sibling(tx, created[-1]),
        }
        if carry_from_id is not None:
            payload["carry_from_id"] = carry_from_id
            payload["carry_mode"] = carry_mode
            payload["carry_temp_ids"] = list(c_nodes)
            payload["carry_def_temp_ids"] = list(c_defs)
        tx.emit_sync("node.fill_series", payload)
        return created


def _clone_tree(
    tx: Tx,
    src_root: int,
    kids: dict[int, list[int]],
    parent_id: int | None,
    position: int | None,
    *,
    node_ids_out: list[int] | None = None,
    def_ids_out: list[int] | None = None,
) -> int:
    """Iterative (deep trees) copy of src_root and the snapshotted children."""
    new_root = _clone_one(tx, src_root, parent_id, position, def_ids_out=def_ids_out)
    if node_ids_out is not None:
        node_ids_out.append(new_root)
    stack = [(c, new_root) for c in reversed(kids.get(src_root, []))]
    while stack:
        src, par = stack.pop()
        nid = _clone_one(tx, src, par, None, def_ids_out=def_ids_out)
        if node_ids_out is not None:
            node_ids_out.append(nid)
        stack.extend((c, nid) for c in reversed(kids.get(src, [])))
    return new_root


def _clone_one(
    tx: Tx,
    src_id: int,
    parent_id: int | None,
    position: int | None,
    *,
    def_ids_out: list[int] | None = None,
) -> int:
    src = _node(tx, src_id)
    nid = tx.insert("node", {
        "parent_id": parent_id, "position": -1, "type_id": src["type_id"], "name": src["name"],
        "notes": src["notes"], "expanded": src["expanded"],
        "created_at": tx.now, "modified_at": tx.now,
    })
    _attach(tx, "node", nid, parent_id, position)
    def_map: dict[int, int] = {}
    for d in tx.read(
        "SELECT * FROM field_def WHERE owner_kind = 'node' AND owner_id = ? ORDER BY position, id",
        (src_id,),
    ):
        old = d.pop("id")
        d["owner_id"] = nid
        new_did = tx.insert("field_def", d)
        def_map[old] = new_did
        if def_ids_out is not None:
            def_ids_out.append(new_did)
    for v in tx.read("SELECT * FROM field_value WHERE node_id = ?", (src_id,)):
        v["node_id"] = nid
        v["field_def_id"] = def_map.get(v["field_def_id"], v["field_def_id"])
        tx.insert("field_value", v)
    for t in tx.read("SELECT * FROM node_tag WHERE node_id = ?", (src_id,)):
        tx.insert("node_tag", t | {"node_id": nid})
    return nid


# =============================================================================
# Tags
# =============================================================================

def _node_text_sources(tx: Tx, node_id: int) -> list[str]:
    row = _node(tx, node_id)
    texts = [row["name"], row["notes"]]
    kinds = tuple(k.value for k in F.TAG_PARSED_KINDS)
    texts += [r["value_text"] for r in tx.read(
        "SELECT fv.value_text FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
        f"WHERE fv.node_id = ? AND fd.kind IN ({','.join('?' * len(kinds))})",
        (node_id, *kinds))]
    return texts


def _recompute_parsed_tags(tx: Tx, node_id: int) -> None:
    want: set[str] = set()
    for text in _node_text_sources(tx, node_id):
        want.update(parse_tags(text))
    have = {r["tag"] for r in tx.read(
        "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'parsed'", (node_id,))}
    for t in sorted(have - want):
        tx.delete("node_tag", {"node_id": node_id, "tag": t, "source": "parsed"})
    for t in sorted(want - have):
        tx.insert("node_tag", {"node_id": node_id, "tag": t, "source": "parsed"})


def add_manual_tags(store: Store, ids: Iterable[int], tags: Iterable[str]) -> None:
    ids, norm = list(ids), [normalize_tag(t) for t in tags]
    with store.action(f"Tag {' '.join('#' + t for t in norm)}") as tx:
        changed = False
        for nid in ids:
            _require_live(tx, nid)
            for t in norm:
                pk = {"node_id": nid, "tag": t, "source": "manual"}
                if tx.get("node_tag", pk) is None:
                    tx.insert("node_tag", pk)
                    changed = True
        if changed:
            tx.emit_sync("node.bulk_tags", {"ids": ids, "add": norm, "remove": []})


def remove_manual_tags(store: Store, ids: Iterable[int], tags: Iterable[str]) -> None:
    ids, norm = list(ids), [normalize_tag(t) for t in tags]
    with store.action(f"Untag {' '.join('#' + t for t in norm)}") as tx:
        changed = False
        for nid in ids:
            for t in norm:
                pk = {"node_id": nid, "tag": t, "source": "manual"}
                if tx.get("node_tag", pk) is not None:
                    tx.delete("node_tag", pk)
                    changed = True
        if changed:
            tx.emit_sync("node.bulk_tags", {"ids": ids, "add": [], "remove": norm})


def effective_tags(store: Store | Tx, node_id: int) -> dict[str, set[str]]:
    """tag -> set of sources ('parsed', 'manual', 'type')."""
    out: dict[str, set[str]] = {}
    for r in store.read("SELECT tag, source FROM node_tag WHERE node_id = ?", (node_id,)):
        out.setdefault(r["tag"], set()).add(r["source"])
    row = store.read_one("SELECT type_id FROM node WHERE id = ?", (node_id,))
    if row is None:
        raise NotFoundError(f"node {node_id} not found")
    for t in T.default_tags(store, row["type_id"]):
        out.setdefault(t, set()).add("type")
    return out


# =============================================================================
# Fields
# =============================================================================

def node_fields(db: Store | Tx, node_id: int,
                type_cache: dict[int, list[FieldDef]] | None = None) -> list[FieldDef]:
    """Effective field defs of a node: type fields then ad-hoc fields.
    Pass a dict as type_cache when calling for many nodes in a read-only pass."""
    row = db.read_one("SELECT type_id FROM node WHERE id = ?", (node_id,))
    if row is None:
        raise NotFoundError(f"node {node_id} not found")
    tid = row["type_id"]
    if type_cache is None:
        type_defs = T.effective_type_fields(db, tid)
    else:
        if tid not in type_cache:
            type_cache[tid] = T.effective_type_fields(db, tid)
        type_defs = type_cache[tid]
    return type_defs + T.own_field_defs(db, "node", node_id)


def node_values(db: Store | Tx, node_id: int) -> dict[int, Any]:
    """field_def_id -> parsed value, for every stored value of the node."""
    out = {}
    for r in db.read(
            "SELECT fv.*, fd.kind FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
            "WHERE fv.node_id = ?", (node_id,)):
        out[r["field_def_id"]] = F.from_storage(r["kind"], r["value_text"], r["currency_code"])
    return out


def missing_required(db: Store | Tx, node_id: int,
                     type_cache: dict[int, list[FieldDef]] | None = None) -> list[FieldDef]:
    have = {r["field_def_id"] for r in db.read(
        "SELECT field_def_id FROM field_value WHERE node_id = ?", (node_id,))}
    return [d for d in node_fields(db, node_id, type_cache) if d.required and d.id not in have]


def get_field_def(db: Store | Tx, def_id: int) -> FieldDef:
    return _get_def(db, def_id)  # type: ignore[arg-type]


def _get_def(tx: Tx, def_id: int) -> FieldDef:
    row = tx.get("field_def", def_id)
    if row is None:
        raise NotFoundError(f"field {def_id} not found")
    return FieldDef.from_row(row)


def _find_def(defs: list[FieldDef], def_id: int) -> FieldDef:
    for d in defs:
        if d.id == def_id:
            return d
    raise NotFoundError(f"field {def_id} is not a field of this node")


def set_field_value(store: Store, node_id: int, def_id: int, value: Any,
                    *, default_currency: str = DEFAULT_CURRENCY) -> None:
    """Set a value; `value` may be user text (parsed) or an already-parsed value."""
    with store.action("Set field") as tx:
        _require_live(tx, node_id)
        d = _find_def(node_fields(tx, node_id), def_id)
        if isinstance(value, str):
            value = F.parse(d.kind, value, default_currency=default_currency)
        F.validate(d, value)
        if d.kind is Kind.NODE_LINK and value not in tx.index:
            raise ValidationError(f"no node #{value}")
        if _write_value(tx, node_id, d, value):
            _touch(tx, node_id)
            if d.kind in F.TAG_PARSED_KINDS:
                _recompute_parsed_tags(tx, node_id)
            raw_val = value if d.kind is Kind.NODE_LINK else F.canonical_text(d.kind, value)
            tx.emit_sync("field_value.set", {
                "node_id": node_id, "def_id": def_id, "value": raw_val, "value_kind": d.kind.value,
                "default_currency": default_currency,
            })


def clear_field_value(store: Store, node_id: int, def_id: int) -> None:
    with store.action("Clear field") as tx:
        _require_live(tx, node_id)
        d = _find_def(node_fields(tx, node_id), def_id)
        if d.required:
            raise ValidationError(f"{d.name} is required")
        pk = {"node_id": node_id, "field_def_id": def_id}
        if tx.get("field_value", pk) is not None:
            tx.delete("field_value", pk)
            _touch(tx, node_id)
            if d.kind in F.TAG_PARSED_KINDS:
                _recompute_parsed_tags(tx, node_id)
            tx.emit_sync("field_value.clear", {"node_id": node_id, "def_id": def_id})


def _write_value(tx: Tx, node_id: int, d: FieldDef, value: Any) -> bool:
    text, num, code = F.to_storage(d.kind, value)
    pk = {"node_id": node_id, "field_def_id": d.id}
    data = {"value_text": text, "value_num": num, "currency_code": code}
    if tx.get("field_value", pk) is None:
        tx.insert("field_value", pk | data)
        return True
    return tx.update("field_value", pk, data)


def _type_names_in_scope(tx: Tx, type_id: int) -> set[str]:
    """Names that would collide with a new field on type_id: the type's chain
    plus the own (non-override) defs of every descendant type."""
    names = {d.name.casefold() for d in T.effective_type_fields(tx, type_id)}
    for t in T.type_subtree(tx, type_id)[1:]:
        names.update(d.name.casefold() for d in T.own_field_defs(tx, "type", t)
                     if d.overrides_def_id is None)
    return names


def _parse_kind(kind: Kind | str) -> Kind:
    if isinstance(kind, Kind):
        return kind
    try:
        return Kind(kind)
    except ValueError as e:
        raise ValidationError(f"invalid field kind: {kind!r}") from e


def _prepare_def(kind: Kind | str, opts: dict, default_currency: str) -> tuple[Kind, dict]:
    kind = _parse_kind(kind)
    F.check_options(kind, opts)
    if kind is Kind.DATETIME:
        opts = dict(opts)
        for key in ("min_value", "max_value"):
            if opts.get(key) is not None:
                opts[key] = F.canonical_text(kind, F.parse(kind, opts[key]))
    if opts.get("default_value") is not None:
        probe = FieldDef(0, "", 0, "default", kind, 0, False, None,
                         opts.get("min_value"), opts.get("max_value"), opts.get("regex"),
                         opts.get("enum_values"), None, None,
                         bool(opts.get("allow_cancelled", False)))
        val = F.parse(kind, opts["default_value"], default_currency=default_currency)
        F.validate(probe, val)
        opts = opts | {"default_value": F.canonical_text(kind, val)}
    return kind, opts


def _sync_field_opts(tx: Tx, did: int, opts: dict, *, kind_changed: bool = False) -> dict:
    """Send requested options, using the replica's resolved UTC instants.
    When a field's kind changed to `datetime`, include any existing resolved
    bounds/default too so a server in another time zone writes the same UTC instants."""
    keys = {"default_value", "min_value", "max_value"} & opts.keys()
    if tx.store.is_replica and (keys or kind_changed):
        row = tx.get("field_def", did)
        if row["kind"] == "datetime":
            if kind_changed:
                extra = {k: row[k] for k in ("default_value", "min_value", "max_value") if row[k] is not None}
                return opts | {k: row[k] for k in keys} | extra
            return opts | {k: row[k] for k in keys}
    return opts


def add_field_def(store: Store, owner_kind: str, owner_id: int, name: str, kind: Kind | str,
                  *, default_currency: str = DEFAULT_CURRENCY, **opts: Any) -> int:
    """Add a type field (owner_kind='type') or ad-hoc field (owner_kind='node').
    Options: required, default_value, min_value, max_value, regex, enum_values, rollup."""
    with store.action(f"Add field {name!r}") as tx:
        did = _add_field_def(tx, owner_kind, owner_id, name, kind, default_currency, opts)
        tx.emit_sync("field_def.add", {
            "owner_kind": owner_kind, "owner_id": owner_id, "name": name.strip(),
            "kind": _parse_kind(kind).value, "default_currency": default_currency,
            "temp_id": did, **_sync_field_opts(tx, did, opts),
        })
        return did


def add_bidirectional_node_link(store: Store, source: int, target: int, name: str) -> tuple[int, int]:
    """Create reciprocal node links in one edit, appending `_back` to the return field."""
    name = name.strip()
    with store.action(f"Add bidirectional link {name!r}") as tx:
        source, target = store.resolve_node_ids([source, target])
        if source == target:
            raise ValidationError("choose two different nodes to link")
        _require_all_live(tx, [source, target])
        with tx.suppress_sync():
            source_def = add_field_def(store, "node", source, name, Kind.NODE_LINK)
            target_def = add_field_def(store, "node", target, f"{name}_back", Kind.NODE_LINK)
            set_field_value(store, source, source_def, target)
            set_field_value(store, target, target_def, source)
        tx.emit_sync("field_def.add_link_pair", {
            "src_node_id": source, "dst_node_id": target, "name": name,
            "src_temp_id": source_def, "dst_temp_id": target_def,
        })
        return source_def, target_def


def _add_field_def(tx: Tx, owner_kind: str, owner_id: int, name: str, kind: Kind | str,
                   default_currency: str, opts: dict) -> int:
    name = name.strip()
    if not name:
        raise ValidationError("field name cannot be empty")
    kind, opts = _prepare_def(kind, opts, default_currency)
    if owner_kind == "type":
        T.get_type(tx, owner_id)
        taken = _type_names_in_scope(tx, owner_id)
    elif owner_kind == "node":
        _require_live(tx, owner_id)
        taken = {d.name.casefold() for d in node_fields(tx, owner_id)}
    else:
        raise ValueError(owner_kind)
    if name.casefold() in taken:
        raise NameConflictError(f"a field named {name!r} already exists here")
    pos = len(T.own_field_defs(tx, owner_kind, owner_id))
    did = tx.insert("field_def", {
        "owner_kind": owner_kind, "owner_id": owner_id, "name": name, "kind": kind.value,
        "position": pos, **T.def_options_row(opts),
    })
    if owner_kind == "type":
        _reconcile_type_subtree(tx, owner_id, default_currency, defaults_for={did})
    else:
        _reconcile_fields(tx, owner_id, default_currency, defaults_for={did})
    return did


def update_field_def(store: Store, def_id: int, *, name: str | None = None,
                     kind: Kind | str | None = None,
                     default_currency: str = DEFAULT_CURRENCY,
                     date_conversions: dict[str, str] | None = None, **opts: Any) -> None:
    """Rename, change kind (all values converted or the whole edit fails), or
    change options of a base def."""
    with store.action("Edit field") as tx:
        d = _get_def(tx, def_id)
        if d.overrides_def_id is not None:
            raise ValidationError("edit overrides with set_field_override")
        new_kind = _parse_kind(kind) if kind is not None else d.kind
        merged = {k: getattr(d, k) for k in F.OPTION_KEYS} | opts
        if new_kind is not Kind.CHECKBOX and "allow_cancelled" not in opts:
            merged["allow_cancelled"] = False
        new_kind, merged = _prepare_def(new_kind, merged, default_currency)
        changes: dict[str, Any] = T.def_options_row(merged) | {"kind": new_kind.value}
        if name is not None and name.strip().casefold() != d.name.casefold():
            name = name.strip()
            if d.owner_kind == "type":
                taken = _type_names_in_scope(tx, d.owner_id)
            else:
                taken = {x.name.casefold() for x in node_fields(tx, d.owner_id)}
            if name.casefold() in taken:
                raise NameConflictError(f"a field named {name!r} already exists here")
        if name is not None:
            changes["name"] = name.strip()
        converted: dict[str, str] = {}
        if new_kind is not d.kind:
            # Local midnight and the calendar day of an instant depend on
            # the editing device's time zone. Key by the original text so
            # another writer's changed value cannot receive an old result.
            local_time = new_kind is Kind.DATETIME or (d.kind is Kind.DATETIME and new_kind is Kind.DATE)
            for v in tx.read("SELECT * FROM field_value WHERE field_def_id = ?", (def_id,)):
                source = v["value_text"]
                if local_time and date_conversions and source in date_conversions:
                    new = F.parse(new_kind, date_conversions[source])
                else:
                    old = F.from_storage(d.kind, source, v["currency_code"])
                    new = F.convert(old, d.kind, new_kind, default_currency=default_currency)
                text, num, code = F.to_storage(new_kind, new)
                if local_time and store.is_replica:
                    converted[source] = text
                tx.update("field_value", v, {"value_text": text, "value_num": num,
                                             "currency_code": code})
        # The same text can be a literal before a kind change and an ID
        # afterwards. Keep both sides typed for replica remapping and undo.
        typed_default = new_kind is not d.kind or changes.get("default_value") != d.default_value
        tx.update("field_def", def_id, changes, always=("kind", "default_value") if typed_default else ())
        if d.owner_kind == "type" and "name" in changes:
            _reconcile_type_subtree(tx, d.owner_id, default_currency)
        affected = {v["node_id"] for v in tx.read(
            "SELECT node_id FROM field_value WHERE field_def_id = ?", (def_id,))}
        for nid in affected:
            _recompute_parsed_tags(tx, nid)
        payload: dict[str, Any] = {
            "def_id": def_id,
            "default_currency": default_currency,
            **_sync_field_opts(tx, def_id, opts, kind_changed=new_kind is not d.kind),
        }
        if converted:
            payload["date_conversions"] = converted
        if name is not None:
            payload["name"] = name
        if kind is not None:
            payload["kind"] = _parse_kind(kind).value
        elif opts.get("default_value") is not None:
            # Preserve the kind for local remapping without asking the
            # server to change it on a default-only edit.
            payload["default_kind"] = d.kind.value
        tx.emit_sync("field_def.update", payload)


def delete_field_def(store: Store, def_id: int) -> None:
    with store.action("Delete field") as tx:
        _delete_def(tx, def_id)
        tx.emit_sync("field_def.delete", {"def_id": def_id})


def _delete_def(tx: Tx, def_id: int) -> None:
    d = _get_def(tx, def_id)
    for o in tx.read("SELECT id FROM field_def WHERE overrides_def_id = ?", (def_id,)):
        tx.delete("field_def", o["id"])
    affected = []
    for v in tx.read("SELECT * FROM field_value WHERE field_def_id = ?", (def_id,)):
        tx.delete("field_value", v)
        affected.append(v["node_id"])
    tx.delete("field_def", def_id)
    if d.kind in F.TAG_PARSED_KINDS:
        for nid in affected:
            _recompute_parsed_tags(tx, nid)


def set_field_override(store: Store, type_id: int, base_def_id: int, *,
                       default_currency: str = DEFAULT_CURRENCY,
                       **opts: Any) -> None:
    """Override options of an inherited field on a subtype. Pass no options to
    remove the override."""
    with store.action("Override field") as tx:
        base = _get_def(tx, base_def_id)
        chain_ids = [t.id for t in T.type_chain(tx, type_id)]
        if base.owner_kind != "type" or base.owner_id not in chain_ids[:-1]:
            raise ValidationError("can only override a field inherited from an ancestor type")
        existing = tx.read_one(
            "SELECT id FROM field_def WHERE owner_kind = 'type' AND owner_id = ? "
            "AND overrides_def_id = ?", (type_id, base_def_id))
        if existing is not None:
            tx.delete("field_def", existing["id"])
        if not opts:
            tx.emit_sync("field_def.override", {
                "type_id": type_id, "base_def_id": base_def_id, "reset": True,
                "default_currency": default_currency,
            })
            return
        merged = {k: getattr(base, k) for k in F.OPTION_KEYS} | opts
        _, merged = _prepare_def(base.kind, merged, default_currency)
        did = tx.insert("field_def", {
            "owner_kind": "type", "owner_id": type_id, "name": base.name,
            "kind": base.kind.value, "position": -1, "overrides_def_id": base_def_id,
            **T.def_options_row(merged),
        })
        _reconcile_type_subtree(tx, type_id, default_currency)
        tx.emit_sync("field_def.override", {
            "type_id": type_id, "base_def_id": base_def_id, "temp_id": did,
            "default_currency": default_currency, **_sync_field_opts(tx, did, opts),
        })


def promote_field(store: Store, adhoc_def_id: int, type_id: int | None = None, *,
                  default_currency: str = DEFAULT_CURRENCY) -> int:
    """Turn an ad-hoc field into a type field on the node's type (or an
    ancestor), absorbing same-named convertible ad-hoc fields on all nodes of
    that type subtree. Returns the new def id."""
    with store.action("Promote field") as tx:
        a = _get_def(tx, adhoc_def_id)
        if not a.is_adhoc:
            raise ValidationError("field is not an ad-hoc field")
        node_type = _node(tx, a.owner_id)["type_id"]
        target = node_type if type_id is None else type_id
        if target not in [t.id for t in T.type_chain(tx, node_type)]:
            raise ValidationError("target type must be the node's type or an ancestor")
        opts = {k: getattr(a, k) for k in F.OPTION_KEYS}
        new_did = _add_field_def(tx, "type", target, a.name, a.kind, default_currency, opts)
        tx.emit_sync("field_def.promote", {
            "adhoc_def_id": adhoc_def_id, "type_id": target, "temp_id": new_did,
            "default_currency": default_currency,
        })
        return new_did


def move_field_to_node(store: Store, src_node_id: int, def_id: int, dst_node_id: int) -> int:
    """Move a field (and its value) from `src_node_id` to `dst_node_id` as one
    undoable step. Ad-hoc fields are removed from the source node; type fields
    move their value (leaving the type definition intact). Returns the target
    node's field def id."""
    with store.action("Move field") as tx:
        _require_live(tx, src_node_id)
        _require_live(tx, dst_node_id)
        if src_node_id == dst_node_id:
            raise ValidationError("source and target node are the same")
        d = _find_def(node_fields(tx, src_node_id), def_id)
        val_pk = {"node_id": src_node_id, "field_def_id": d.id}
        val_row = tx.get("field_value", val_pk)
        if not d.is_adhoc:
            if val_row is None:
                raise ValidationError(f"{d.name!r} has no value to move")
            if d.required:
                raise ValidationError(f"{d.name!r} is required on this node")

        dst_defs = {x.name.casefold(): x for x in node_fields(tx, dst_node_id)}
        existing = dst_defs.get(d.name.casefold())
        created_new_def = False
        if existing is not None:
            if existing.kind is not d.kind:
                raise NameConflictError(
                    f"target node already has a {existing.kind.value} field named {existing.name!r}"
                )
            if val_row is not None and tx.get("field_value", {"node_id": dst_node_id, "field_def_id": existing.id}) is not None:
                raise NameConflictError(f"target node already has a value for {existing.name!r}")
            dst_def = existing
        else:
            opts = {k: getattr(d, k) for k in F.OPTION_KEYS}
            if not d.is_adhoc:
                opts["required"] = False
            pos = len(T.own_field_defs(tx, "node", dst_node_id))
            new_did = tx.insert("field_def", {
                "owner_kind": "node", "owner_id": dst_node_id, "name": d.name,
                "kind": d.kind.value, "position": pos, **T.def_options_row(opts),
            })
            dst_def = _get_def(tx, new_did)
            created_new_def = True

        if val_row is not None:
            parsed = F.from_storage(d.kind, val_row["value_text"], val_row["currency_code"])
            F.validate(dst_def, parsed)
            _write_value(tx, dst_node_id, dst_def, parsed)
            tx.delete("field_value", val_pk)

        if d.is_adhoc:
            tx.delete("field_def", d.id)

        _touch(tx, src_node_id)
        _touch(tx, dst_node_id)
        if d.kind in F.TAG_PARSED_KINDS:
            _recompute_parsed_tags(tx, src_node_id)
            _recompute_parsed_tags(tx, dst_node_id)
        move_payload: dict[str, Any] = {
            "src_node_id": src_node_id, "def_id": def_id, "dst_node_id": dst_node_id,
        }
        if created_new_def:
            move_payload["temp_id"] = dst_def.id
        tx.emit_sync("field_def.move_to_node", move_payload)
        return dst_def.id


# ---- reconciliation ------------------------------------------------------------

def _unique_adhoc_name(base: str, taken: set[str]) -> str:
    cand = f"{base} (old)"
    n = 2
    while cand.casefold() in taken:
        cand = f"{base} (old {n})"
        n += 1
    return cand


def _try_convert(value: Any, src: Kind, dst: FieldDef, cur: str) -> Any | None:
    try:
        v = F.convert(value, src, dst.kind, default_currency=cur)
        F.validate(dst, v)
        return v
    except ValidationError:
        return None


def _reconcile_fields(tx: Tx, node_id: int, cur: str = DEFAULT_CURRENCY,
                      defaults_for: set[int] | None = None) -> None:
    """Make a node's stored fields consistent with its current type:
    1. values of type fields no longer in its chain move to a same-named type
       field if convertible; unchecked checkbox values are dropped, and other
       values become ad-hoc fields;
    2. ad-hoc fields colliding with a type field are absorbed if convertible,
       else renamed 'name (old)';
    3. type fields with defaults but no value get the default (only defs in
       `defaults_for`; None = all)."""
    node = _node(tx, node_id)
    type_defs = T.effective_type_fields(tx, node["type_id"])
    by_name = {d.name.casefold(): d for d in type_defs}
    eff_ids = {d.id for d in type_defs}
    values = {r["field_def_id"]: r for r in tx.read(
        "SELECT * FROM field_value WHERE node_id = ?", (node_id,))}

    def taken() -> set[str]:
        return set(by_name) | {d.name.casefold() for d in T.own_field_defs(tx, "node", node_id)}

    def move_value(row: dict, src: FieldDef, dst: FieldDef, value: Any) -> None:
        tx.delete("field_value", row)
        text, num, code = F.to_storage(dst.kind, value)
        tx.insert("field_value", {"node_id": node_id, "field_def_id": dst.id, "value_text": text,
                                  "value_num": num, "currency_code": code})
        values.pop(src.id, None)
        values[dst.id] = {"field_def_id": dst.id}

    def new_adhoc(src: FieldDef, name: str) -> FieldDef:
        pos = len(T.own_field_defs(tx, "node", node_id))
        did = tx.insert("field_def", {
            "owner_kind": "node", "owner_id": node_id, "name": name, "kind": src.kind.value,
            "position": pos, **T.def_options_row({k: getattr(src, k) for k in F.OPTION_KEYS}),
        })
        return _get_def(tx, did)

    # 1. orphaned type-field values
    for def_id, row in list(values.items()):
        src = _get_def(tx, def_id)
        if src.owner_kind != "type" or def_id in eff_ids:
            continue
        value = F.from_storage(src.kind, row["value_text"], row["currency_code"])
        dst = by_name.get(src.name.casefold())
        if dst is not None and dst.id not in values:
            conv = _try_convert(value, src.kind, dst, cur)
            if conv is not None:
                move_value(row, src, dst, conv)
                continue
        if src.kind is Kind.CHECKBOX and value is False:
            tx.delete("field_value", row)
            values.pop(src.id, None)
            continue
        name = src.name if src.name.casefold() not in taken() else _unique_adhoc_name(src.name, taken())
        move_value(row, src, new_adhoc(src, name), value)

    # 2. ad-hoc fields colliding with type fields
    for a in T.own_field_defs(tx, "node", node_id):
        dst = by_name.get(a.name.casefold())
        if dst is None:
            continue
        row = values.get(a.id)
        if row is None:
            tx.delete("field_def", a.id)
            continue
        value = F.from_storage(a.kind, row["value_text"], row["currency_code"])
        if dst.id not in values:
            conv = _try_convert(value, a.kind, dst, cur)
            if conv is not None:
                move_value(row, a, dst, conv)
                tx.delete("field_def", a.id)
                continue
        tx.update("field_def", a.id, {"name": _unique_adhoc_name(a.name, taken())})

    # 3. defaults
    for d in type_defs:
        if d.id not in values and d.default_value is not None and (
                defaults_for is None or d.id in defaults_for):
            _write_value(tx, node_id, d, F.parse(d.kind, d.default_value, default_currency=cur))
            values[d.id] = {"field_def_id": d.id}


def _reconcile_type_subtree(tx: Tx, type_id: int, cur: str,
                            defaults_for: set[int] | None = frozenset()) -> None:
    subtree = T.type_subtree(tx, type_id)
    for r in tx.read(
            f"SELECT id FROM node WHERE type_id IN ({','.join('?' * len(subtree))})", subtree):
        _reconcile_fields(tx, r["id"], cur, defaults_for)
        _recompute_parsed_tags(tx, r["id"])


# =============================================================================
# Types
# =============================================================================

def _check_type_name(tx: Tx, name: str, exclude: int | None = None) -> str:
    name = name.strip()
    if not name:
        raise ValidationError("type name cannot be empty")
    r = tx.read_one("SELECT id FROM type WHERE name = ? COLLATE NOCASE", (name,))
    if r is not None and r["id"] != exclude:
        raise NameConflictError(f"a type named {name!r} already exists")
    return name


def create_type(store: Store, name: str, parent_id: int = ROOT_TYPE_ID,
                position: int | None = None, icon: str | None = None,
                color: str | None = None) -> int:
    with store.action(f"Create type {name!r}") as tx:
        name = _check_type_name(tx, name)
        T.get_type(tx, parent_id)
        tid = tx.insert("type", {"parent_id": parent_id, "position": -1, "name": name,
                                 "icon": icon, "color": color})
        _attach(tx, "type", tid, parent_id, position)
        tx.emit_sync("type.create", {
            "name": name, "parent_id": parent_id, "position": position,
            **({"next_id": _next_sibling(tx, tid, "type")} if position is not None else {}),
            "icon": icon, "color": color, "temp_id": tid,
        })
        return tid


def rename_type(store: Store, type_id: int, name: str) -> None:
    with store.action(f"Rename type to {name!r}") as tx:
        if T.get_type(tx, type_id).builtin:
            raise ValidationError("the built-in type cannot be renamed")
        clean = _check_type_name(tx, name, exclude=type_id)
        if tx.update("type", type_id, {"name": clean}):
            tx.emit_sync("type.rename", {"type_id": type_id, "name": clean})


def set_type_style(store: Store, type_id: int, *, icon: str | None = None,
                   color: str | None = None) -> None:
    with store.action("Edit type style") as tx:
        current = T.get_type(tx, type_id)
        changes = {k: v for k, v in (("icon", icon or None), ("color", color or None))
                   if getattr(current, k) != v}
        if changes and tx.update("type", type_id, changes):
            tx.emit_sync("type.style", {"type_id": type_id, **changes})


def set_type_child_type(store: Store, type_id: int, child_type_id: int | None) -> None:
    """New nodes created under a node of type_id get child_type_id (None:
    inherit the setting from the parent type, or plain Node)."""
    with store.action("Set child type") as tx:
        T.get_type(tx, type_id)
        if child_type_id is not None:
            T.get_type(tx, child_type_id)
        if tx.update("type", type_id, {"child_type_id": child_type_id}):
            tx.emit_sync("type.child_type", {
                "type_id": type_id, "child_type_id": child_type_id,
            })


def set_type_default_tags(store: Store, type_id: int, tags: Iterable[str]) -> None:
    norm = {normalize_tag(t) for t in tags}
    with store.action("Edit type default tags") as tx:
        T.get_type(tx, type_id)
        have = set(T.own_default_tags(tx, type_id))
        for t in sorted(have - norm):
            tx.delete("type_default_tag", {"type_id": type_id, "tag": t})
        for t in sorted(norm - have):
            tx.insert("type_default_tag", {"type_id": type_id, "tag": t})
        if have != norm:
            # Older servers read the full list. New servers merge only the diff.
            tx.emit_sync("type.style", {
                "type_id": type_id, "tags": sorted(norm),
                "add_tags": sorted(norm - have), "remove_tags": sorted(have - norm),
            })


def move_type(store: Store, type_id: int, parent_id: int, position: int | None = None, *,
              default_currency: str = DEFAULT_CURRENCY) -> None:
    with store.action("Move type") as tx:
        t = T.get_type(tx, type_id)
        if t.builtin:
            raise MoveError("the built-in type cannot be moved")
        subtree = T.type_subtree(tx, type_id)
        if parent_id in subtree:
            raise MoveError("cannot move a type under itself")
        T.get_type(tx, parent_id)
        if parent_id != t.parent_id:
            chain_names = {d.name.casefold() for d in T.effective_type_fields(tx, parent_id)}
            own = {d.name.casefold() for s in subtree for d in T.own_field_defs(tx, "type", s)
                   if d.overrides_def_id is None}
            clash = chain_names & own
            if clash:
                raise NameConflictError(f"field name conflict: {', '.join(sorted(clash))}")
        _detach(tx, "type", type_id)
        _attach(tx, "type", type_id, parent_id, position)
        if parent_id != t.parent_id:
            # overrides of fields no longer inherited are dropped
            for s in subtree:
                inherited = {d.id for d in T.effective_type_fields(tx, s)}
                for o in T.own_field_defs(tx, "type", s):
                    if o.overrides_def_id is not None and o.overrides_def_id not in inherited:
                        tx.delete("field_def", o.id)
            _reconcile_type_subtree(tx, type_id, default_currency, defaults_for=None)
        tx.emit_sync("type.move", {
            "type_id": type_id, "parent_id": parent_id, "position": position,
            **({"next_id": _next_sibling(tx, type_id, "type")} if position is not None else {}),
            "default_currency": default_currency,
        })


def change_node_type(store: Store, ids: Iterable[int], type_id: int, *,
                     default_currency: str = DEFAULT_CURRENCY) -> None:
    ids = list(ids)
    with store.action(f"Change type of {_plural(len(ids), 'node')}") as tx:
        T.get_type(tx, type_id)
        changed: list[int] = []
        for nid in ids:
            _require_live(tx, nid)
            if tx.update("node", nid, {"type_id": type_id}):
                _touch(tx, nid)
                _reconcile_fields(tx, nid, default_currency)
                _recompute_parsed_tags(tx, nid)
                changed.append(nid)
        if changed:
            tx.emit_sync("node.change_type", {
                "ids": changed, "type_id": type_id, "default_currency": default_currency,
            })


def delete_type(store: Store, type_id: int, reassign: bool = False) -> None:
    """Delete a type. Child types move to its parent. If nodes use it, raise
    TypeInUseError unless reassign=True (nodes then get the parent type)."""
    with store.action("Delete type") as tx:
        t = T.get_type(tx, type_id)
        if t.builtin:
            raise ValidationError("the built-in type cannot be deleted")
        users = [r["id"] for r in tx.read("SELECT id FROM node WHERE type_id = ?", (type_id,))]
        if users and not reassign:
            raise TypeInUseError(t.name, len(users))
        parent = t.parent_id
        assert parent is not None
        affected_types = T.type_subtree(tx, type_id)[1:]
        for child in T.child_types(tx, type_id):
            _detach(tx, "type", child.id)
            _attach(tx, "type", child.id, parent, None)
        for nid in users:
            tx.update("node", nid, {"type_id": parent})
            _touch(tx, nid)
        nodes = set(users)
        if affected_types:
            nodes.update(r["id"] for r in tx.read(
                f"SELECT id FROM node WHERE type_id IN ({','.join('?' * len(affected_types))})",
                affected_types))
        for nid in sorted(nodes):
            _reconcile_fields(tx, nid, defaults_for=set())
        for d in T.own_field_defs(tx, "type", type_id):
            if tx.get("field_def", d.id) is not None:
                _delete_def(tx, d.id)
        for tag in T.own_default_tags(tx, type_id):
            tx.delete("type_default_tag", {"type_id": type_id, "tag": tag})
        for r in tx.read("SELECT id FROM type WHERE child_type_id = ?", (type_id,)):
            tx.update("type", r["id"], {"child_type_id": None})
        tx.update("type", type_id, {"child_type_id": None})
        _detach(tx, "type", type_id)
        tx.delete("type", type_id)
        for nid in sorted(nodes):
            _recompute_parsed_tags(tx, nid)
        tx.emit_sync("type.delete", {"type_id": type_id, "reassign": reassign})


# =============================================================================
# Bookmarks & saved searches
# =============================================================================

def set_bookmark(store: Store, node_id: int, *, letter: str | None = None,
                 name: str | None = None) -> int:
    with store.action("Set bookmark") as tx:
        row = _node(tx, node_id)
        if letter is not None:
            if len(letter) != 1 or not letter.isalpha() or not letter.isascii():
                raise ValidationError("bookmark letter must be a single ASCII letter")
            old = tx.read_one("SELECT id FROM bookmark WHERE letter = ?", (letter,))
            if old is not None:
                tx.delete("bookmark", old["id"])
        label = name or row["name"]
        bid = tx.insert("bookmark", {"letter": letter, "name": label, "node_id": node_id,
                                     "position": _count(tx, "bookmark")})
        tx.emit_sync("bookmark.add", {
            "node_id": node_id, "letter": letter, "name": name, "temp_id": bid,
        })
        return bid


def delete_bookmark(store: Store, bookmark_id: int) -> None:
    with store.action("Delete bookmark") as tx:
        tx.delete("bookmark", bookmark_id)
        tx.emit_sync("bookmark.delete", {"bookmark_id": bookmark_id})


VALID_SEARCH_VIEW_MODES = ("list", "tree")


def _validate_search_view_mode(view_mode: str) -> str:
    if view_mode not in VALID_SEARCH_VIEW_MODES:
        raise ValidationError("saved search view_mode must be 'list' or 'tree'")
    return view_mode


def save_search(store: Store, name: str, query: str, *, view_mode: str | None = None) -> int:
    from treenode.core.query import strip_query_prefix
    name = name.strip()
    q = strip_query_prefix(query)
    if not q:
        raise ValidationError("query cannot be empty")
    vm = _validate_search_view_mode(view_mode) if view_mode is not None else None
    with store.action(f"Save search {name!r}") as tx:
        if not name:
            raise ValidationError("search name cannot be empty")
        old = tx.read_one("SELECT id FROM saved_search WHERE name = ?", (name,))
        if old is not None:
            patch: dict[str, Any] = {"query": q}
            payload: dict[str, Any] = {"query": query, "search_id": old["id"]}
            if vm is not None:
                patch["view_mode"] = vm
                payload["view_mode"] = vm
            if tx.update("saved_search", old["id"], patch):
                tx.emit_sync("saved_search.update", payload)
            return old["id"]
        insert_vm = vm or "list"
        sid = tx.insert("saved_search", {"name": name, "query": q,
                                         "position": _count(tx, "saved_search"),
                                         "view_mode": insert_vm})
        payload = {"name": name, "query": query, "temp_id": sid}
        if insert_vm != "list":
            payload["view_mode"] = insert_vm
        tx.emit_sync("saved_search.save", payload)
        return sid


def update_search_query(store: Store, search_id: int, query: str) -> None:
    """Edit a known search without recreating it under a stale name."""
    from treenode.core.query import strip_query_prefix

    q = strip_query_prefix(query)
    if not q:
        raise ValidationError("query cannot be empty")
    with store.action("Edit saved search") as tx:
        if tx.update("saved_search", search_id, {"query": q}):
            tx.emit_sync("saved_search.update", {"search_id": search_id, "query": query})


def delete_search(store: Store, search_id: int) -> None:
    with store.action("Delete saved search") as tx:
        tx.delete("saved_search", search_id)
        tx.emit_sync("saved_search.delete", {"search_id": search_id})


def _count(tx: Tx, table: str) -> int:
    return tx.scalar(f"SELECT COUNT(*) FROM {table}") or 0


def rename_bookmark(store: Store, bookmark_id: int, name: str) -> None:
    with store.action("Rename bookmark") as tx:
        if not name.strip():
            raise ValidationError("bookmark name cannot be empty")
        if tx.update("bookmark", bookmark_id, {"name": name.strip()}):
            tx.emit_sync("bookmark.rename", {"bookmark_id": bookmark_id, "name": name.strip()})


def shift_bookmark(store: Store, bookmark_id: int, delta: int) -> bool:
    with store.action("Reorder bookmark") as tx:
        ids = [r["id"] for r in tx.read("SELECT id FROM bookmark ORDER BY position, id")]
        if bookmark_id not in ids:
            raise NotFoundError("bookmark not found")
        i = ids.index(bookmark_id)
        j = max(0, min(len(ids) - 1, i + delta))
        if i == j:
            return False
        ids.insert(j, ids.pop(i))
        for pos, b in enumerate(ids):
            tx.update("bookmark", b, {"position": pos})
        tx.emit_sync("bookmark.shift", {
            "bookmark_id": bookmark_id, "delta": delta, "next_id": _next_in(ids, bookmark_id),
        })
        return True


def rename_search(store: Store, search_id: int, name: str) -> None:
    with store.action("Rename saved search") as tx:
        name = name.strip()
        if not name:
            raise ValidationError("search name cannot be empty")
        other = tx.read_one("SELECT id FROM saved_search WHERE name = ?", (name,))
        if other is not None and other["id"] != search_id:
            raise NameConflictError(f"a saved search named {name!r} exists")
        if tx.update("saved_search", search_id, {"name": name}):
            row = tx.get("saved_search", search_id)
            assert row is not None
            tx.emit_sync("saved_search.update", {
                "search_id": search_id, "name": name, "rename_only": True,
                "query": "?" + row["query"],  # required by older servers
            })


def set_search_pinned(store: Store, search_id: int, pinned: bool) -> None:
    """Pin a saved search as a quick shortcut (web app chips), synced to all devices."""
    with store.action(f"{'Pin' if pinned else 'Unpin'} saved search") as tx:
        if tx.get("saved_search", search_id) is None:
            raise NotFoundError(f"saved search {search_id} not found")
        if tx.update("saved_search", search_id, {"pinned": 1 if pinned else 0}):
            tx.emit_sync("saved_search.pin", {"search_id": search_id, "pinned": bool(pinned)})


def set_search_view_mode(store: Store, search_id: int, view_mode: str) -> None:
    """Set whether a pinned saved search opens as a flat 'list' or filtered 'tree'."""
    vm = _validate_search_view_mode(view_mode)
    with store.action(f"Set saved search view to {vm}") as tx:
        if tx.get("saved_search", search_id) is None:
            raise NotFoundError(f"saved search {search_id} not found")
        if tx.update("saved_search", search_id, {"view_mode": vm}):
            tx.emit_sync("saved_search.view_mode", {"search_id": search_id, "view_mode": vm})


def shift_search(store: Store, search_id: int, delta: int) -> bool:
    with store.action("Reorder saved search") as tx:
        ids = [r["id"] for r in tx.read("SELECT id FROM saved_search ORDER BY position, id")]
        if search_id not in ids:
            raise NotFoundError(f"saved search {search_id} not found")
        i = ids.index(search_id)
        j = max(0, min(len(ids) - 1, i + delta))
        if i == j:
            return False
        ids.insert(j, ids.pop(i))
        for pos, s in enumerate(ids):
            tx.update("saved_search", s, {"position": pos})
        tx.emit_sync("saved_search.shift", {
            "search_id": search_id, "delta": delta, "next_id": _next_in(ids, search_id),
        })
        return True


def _validate_voice_name(raw: str) -> str:
    name = raw.strip()
    if not name:
        raise ValidationError("voice readout name cannot be empty")
    if "/" in name:
        raise ValidationError("voice readout name cannot contain '/'")
    return name


def _validate_voice_query(raw: str) -> str:
    from treenode.core.query import expand_date_templates, parse_query, strip_query_prefix
    q = strip_query_prefix(raw)
    if not q:
        raise ValidationError("voice readout query cannot be empty")
    parse_query(expand_date_templates(q))
    return q


def _validate_max_words(max_words: int) -> int:
    if isinstance(max_words, bool) or not isinstance(max_words, int) or max_words < 0:
        raise ValidationError("max_words must be a non-negative integer (0 = all words)")
    return max_words


def save_voice_readout(
    store: Store,
    name: str,
    query: str,
    max_words: int = 10,
    *,
    skip_tags: bool = False,
) -> int:
    clean_name = _validate_voice_name(name)
    q = _validate_voice_query(query)
    mw = _validate_max_words(max_words)
    st = 1 if skip_tags else 0
    with store.action(f"Save voice readout {clean_name!r}") as tx:
        old = tx.read_one("SELECT id FROM voice_readout WHERE name = ? COLLATE NOCASE", (clean_name,))
        if old is not None:
            update_voice_readout(store, old["id"], name=clean_name, query=q, max_words=mw, skip_tags=bool(st))
            return old["id"]
        vid = tx.insert("voice_readout", {
            "name": clean_name,
            "query": q,
            "max_words": mw,
            "position": _count(tx, "voice_readout"),
            "skip_tags": st,
        })
        tx.emit_sync("voice_readout.save", {
            "name": clean_name, "query": q, "max_words": mw, "skip_tags": bool(st), "temp_id": vid,
        })
        return vid


def update_voice_readout(
    store: Store,
    readout_id: int,
    *,
    name: str | None = None,
    query: str | None = None,
    max_words: int | None = None,
    skip_tags: bool | None = None,
) -> None:
    with store.action("Edit voice readout") as tx:
        row = tx.get("voice_readout", readout_id)
        if row is None:
            raise NotFoundError(f"voice readout {readout_id} not found")
        new_name = _validate_voice_name(name) if name is not None else row["name"]
        new_query = _validate_voice_query(query) if query is not None else row["query"]
        new_mw = _validate_max_words(max_words) if max_words is not None else row["max_words"]
        new_st = (1 if skip_tags else 0) if skip_tags is not None else int(row.get("skip_tags", 0))
        other = tx.read_one(
            "SELECT id FROM voice_readout WHERE name = ? COLLATE NOCASE",
            (new_name,),
        )
        if other is not None and other["id"] != readout_id:
            raise NameConflictError(f"a voice readout named {new_name!r} exists")
        if tx.update("voice_readout", readout_id, {
            "name": new_name, "query": new_query, "max_words": new_mw, "skip_tags": new_st,
        }):
            tx.emit_sync("voice_readout.update", {
                "readout_id": readout_id,
                "name": new_name,
                "query": new_query,
                "max_words": new_mw,
                "skip_tags": bool(new_st),
            })


def shift_voice_readout(store: Store, readout_id: int, delta: int) -> bool:
    with store.action("Reorder voice readout") as tx:
        ids = [r["id"] for r in tx.read("SELECT id FROM voice_readout ORDER BY position, id")]
        if readout_id not in ids:
            raise NotFoundError(f"voice readout {readout_id} not found")
        i = ids.index(readout_id)
        j = max(0, min(len(ids) - 1, i + delta))
        if i == j:
            return False
        ids.insert(j, ids.pop(i))
        for pos, v in enumerate(ids):
            tx.update("voice_readout", v, {"position": pos})
        tx.emit_sync("voice_readout.shift", {
            "readout_id": readout_id, "delta": delta, "next_id": _next_in(ids, readout_id),
        })
        return True


def set_voice_readout_pinned(store: Store, readout_id: int, pinned: bool) -> None:
    """Pin a voice readout as a quick chip above the tree (synced to all devices)."""
    with store.action(f"{'Pin' if pinned else 'Unpin'} voice readout") as tx:
        if tx.get("voice_readout", readout_id) is None:
            raise NotFoundError(f"voice readout {readout_id} not found")
        if tx.update("voice_readout", readout_id, {"pinned": 1 if pinned else 0}):
            tx.emit_sync("voice_readout.pin", {"readout_id": readout_id, "pinned": bool(pinned)})


def delete_voice_readout(store: Store, readout_id: int) -> None:
    with store.action("Delete voice readout") as tx:
        tx.delete("voice_readout", readout_id)
        tx.emit_sync("voice_readout.delete", {"readout_id": readout_id})


# =============================================================================
# Context / Batch Planner
# =============================================================================


def _validate_planner_context_name(name: str) -> str:
    clean = name.strip()
    if not clean:
        raise ValidationError("context name cannot be empty")
    return clean


def _validate_planner_cost(cost: float) -> float:
    import math
    if isinstance(cost, bool):
        raise ValidationError("context cost must be a positive number")
    try:
        v = float(cost)
    except (TypeError, ValueError):
        raise ValidationError("context cost must be a positive number") from None
    if not math.isfinite(v) or v <= 0:
        raise ValidationError("context cost must be a positive number")
    return v


def _validate_planner_profile_name(name: str) -> str:
    clean = name.strip()
    if not clean:
        raise ValidationError("profile name cannot be empty")
    return clean


def _ensure_planner_profile(tx: Tx, profile_id: int) -> int:
    pid = int(profile_id)
    if tx.get("planner_profile", pid) is None:
        if pid == 1 and _count(tx, "planner_profile") == 0:
            tx.insert("planner_profile", {"id": 1, "name": "Default", "position": 0})
        else:
            raise NotFoundError(f"planner profile {pid} not found")
    return pid


def create_planner_profile(store: Store, name: str) -> int:
    clean_name = _validate_planner_profile_name(name)
    with store.action(f"Create planner profile {clean_name!r}") as tx:
        if tx.read_one("SELECT id FROM planner_profile WHERE name = ? COLLATE NOCASE", (clean_name,)) is not None:
            raise NameConflictError(f"a planner profile named {clean_name!r} exists")
        pid = tx.insert("planner_profile", {
            "name": clean_name,
            "position": _count(tx, "planner_profile"),
        })
        tx.emit_sync("planner_profile.create", {"name": clean_name, "temp_id": pid})
        return pid


def rename_planner_profile(store: Store, profile_id: int, name: str) -> None:
    clean_name = _validate_planner_profile_name(name)
    with store.action(f"Rename planner profile to {clean_name!r}") as tx:
        if tx.get("planner_profile", profile_id) is None:
            raise NotFoundError(f"planner profile {profile_id} not found")
        other = tx.read_one(
            "SELECT id FROM planner_profile WHERE name = ? COLLATE NOCASE", (clean_name,)
        )
        if other is not None and other["id"] != profile_id:
            raise NameConflictError(f"a planner profile named {clean_name!r} exists")
        if tx.update("planner_profile", profile_id, {"name": clean_name}):
            tx.emit_sync("planner_profile.rename", {"profile_id": profile_id, "name": clean_name})


def delete_planner_profile(store: Store, profile_id: int) -> None:
    from treenode.core.planner import planner_state_key

    with store.action("Delete planner profile") as tx:
        if tx.get("planner_profile", profile_id) is None:
            raise NotFoundError(f"planner profile {profile_id} not found")
        if _count(tx, "planner_profile") <= 1:
            raise ValidationError("cannot delete the last planner profile")
        for r in tx.read("SELECT id FROM planner_context WHERE profile_id = ?", (profile_id,)):
            tx.delete("planner_context", r["id"])
        for kind in ("config", "session"):
            skey = planner_state_key(kind, profile_id)
            if tx.get("planner_state", skey) is not None:
                tx.delete("planner_state", skey)
            if profile_id == 1 and tx.get("planner_state", kind) is not None:
                tx.delete("planner_state", kind)
        tx.delete("planner_profile", profile_id)
        tx.emit_sync("planner_profile.delete", {"profile_id": profile_id})


def save_planner_context(
    store: Store,
    name: str,
    tags: Any,
    cost: float = 1.0,
    *,
    pinned: bool = False,
    profile_id: int = 1,
) -> int:
    from treenode.core.planner import normalize_context_tags

    clean_name = _validate_planner_context_name(name)
    norm_tags = normalize_context_tags(tags)
    clean_cost = _validate_planner_cost(cost)
    pin = 1 if pinned else 0
    tags_json = json.dumps(norm_tags, separators=(",", ":"), ensure_ascii=False)
    with store.action(f"Save planner context {clean_name!r}") as tx:
        pid = _ensure_planner_profile(tx, profile_id)
        old = tx.read_one(
            "SELECT id FROM planner_context WHERE profile_id = ? AND name = ? COLLATE NOCASE",
            (pid, clean_name),
        )
        if old is not None:
            update_planner_context(store, old["id"], name=clean_name, tags=norm_tags,
                                   cost=clean_cost, pinned=bool(pin))
            return old["id"]
        pos = len(tx.read("SELECT id FROM planner_context WHERE profile_id = ?", (pid,)))
        cid = tx.insert("planner_context", {
            "profile_id": pid,
            "name": clean_name,
            "tags": tags_json,
            "cost": clean_cost,
            "position": pos,
            "pinned": pin,
        })
        tx.emit_sync("planner_context.save", {
            "profile_id": pid, "name": clean_name, "tags": norm_tags,
            "cost": clean_cost, "pinned": bool(pin), "temp_id": cid,
        })
        return cid


def update_planner_context(
    store: Store,
    context_id: int,
    *,
    name: str | None = None,
    tags: Any = None,
    cost: float | None = None,
    pinned: bool | None = None,
) -> None:
    from treenode.core.planner import normalize_context_tags

    with store.action("Edit planner context") as tx:
        row = tx.get("planner_context", context_id)
        if row is None:
            raise NotFoundError(f"planner context {context_id} not found")
        pid = int(row.get("profile_id", 1))
        new_name = _validate_planner_context_name(name) if name is not None else row["name"]
        if tags is not None:
            norm_tags = normalize_context_tags(tags)
            new_tags = json.dumps(norm_tags, separators=(",", ":"), ensure_ascii=False)
        else:
            new_tags = row["tags"]
            try:
                norm_tags = json.loads(new_tags or "[]")
            except (TypeError, ValueError):
                norm_tags = []
        new_cost = _validate_planner_cost(cost) if cost is not None else float(row["cost"])
        new_pin = (1 if pinned else 0) if pinned is not None else int(row.get("pinned", 0))
        other = tx.read_one(
            "SELECT id FROM planner_context WHERE profile_id = ? AND name = ? COLLATE NOCASE",
            (pid, new_name),
        )
        if other is not None and other["id"] != context_id:
            raise NameConflictError(f"a planner context named {new_name!r} exists")
        if tx.update("planner_context", context_id, {
            "name": new_name, "tags": new_tags, "cost": new_cost, "pinned": new_pin,
        }):
            tx.emit_sync("planner_context.update", {
                "context_id": context_id,
                "name": new_name,
                "tags": norm_tags,
                "cost": new_cost,
                "pinned": bool(new_pin),
            })


def shift_planner_context(store: Store, context_id: int, delta: int) -> bool:
    with store.action("Reorder planner context") as tx:
        row = tx.get("planner_context", context_id)
        if row is None:
            raise NotFoundError(f"planner context {context_id} not found")
        pid = int(row.get("profile_id", 1))
        ids = [
            r["id"]
            for r in tx.read(
                "SELECT id FROM planner_context WHERE profile_id = ? ORDER BY position, id",
                (pid,),
            )
        ]
        if context_id not in ids:
            raise NotFoundError(f"planner context {context_id} not found")
        i = ids.index(context_id)
        j = max(0, min(len(ids) - 1, i + delta))
        if i == j:
            return False
        ids.insert(j, ids.pop(i))
        for pos, cid in enumerate(ids):
            tx.update("planner_context", cid, {"position": pos})
        tx.emit_sync("planner_context.shift", {
            "context_id": context_id, "delta": delta, "next_id": _next_in(ids, context_id),
        })
        return True


def set_planner_context_pinned(store: Store, context_id: int, pinned: bool) -> None:
    with store.action(f"{'Pin' if pinned else 'Unpin'} planner context") as tx:
        if tx.get("planner_context", context_id) is None:
            raise NotFoundError(f"planner context {context_id} not found")
        if tx.update("planner_context", context_id, {"pinned": 1 if pinned else 0}):
            tx.emit_sync("planner_context.pin", {"context_id": context_id, "pinned": bool(pinned)})


def delete_planner_context(store: Store, context_id: int) -> None:
    with store.action("Delete planner context") as tx:
        tx.delete("planner_context", context_id)
        tx.emit_sync("planner_context.delete", {"context_id": context_id})


def set_planner_config(store: Store, config: dict[str, Any], profile_id: int = 1) -> None:
    from treenode.core.planner import config_to_dict, normalize_config, planner_state_key

    clean = config_to_dict(normalize_config(config))
    raw_json = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    with store.action("Update planner settings") as tx:
        pid = _ensure_planner_profile(tx, profile_id)
        skey = planner_state_key("config", pid)
        if tx.get("planner_state", skey) is None:
            tx.insert("planner_state", {"key": skey, "value_json": raw_json})
            tx.emit_sync("planner_state.set_config", {"profile_id": pid, "config": clean})
        elif tx.update("planner_state", skey, {"value_json": raw_json}):
            tx.emit_sync("planner_state.set_config", {"profile_id": pid, "config": clean})


def set_planner_session(store: Store, session: dict[str, Any], profile_id: int = 1) -> None:
    from treenode.core.planner import normalize_session, planner_state_key, session_to_dict

    clean = session_to_dict(normalize_session(session))
    raw_json = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    with store.action("Update planner session") as tx:
        pid = _ensure_planner_profile(tx, profile_id)
        skey = planner_state_key("session", pid)
        if tx.get("planner_state", skey) is None:
            tx.insert("planner_state", {"key": skey, "value_json": raw_json})
            tx.emit_sync("planner_state.set_session", {"profile_id": pid, "session": clean})
        elif tx.update("planner_state", skey, {"value_json": raw_json}):
            tx.emit_sync("planner_state.set_session", {"profile_id": pid, "session": clean})


# =============================================================================
# Bulk helpers used by the UI
# =============================================================================

def set_expanded_many(store: Store, ids: Iterable[int], expanded: bool) -> None:
    """Fold state for many nodes at once (not undoable)."""
    if store.readonly:
        return
    store.conn.executemany("UPDATE node SET expanded = ? WHERE id = ?",
                           [(int(expanded), i) for i in ids])


def shift_nodes(store: Store, ids: Iterable[int], delta: int) -> bool:
    """Move each topmost node one step up (delta<0) or down among its
    siblings, as one undo group. A node blocked by the list edge (or by a
    blocked selected neighbour) stays put. Returns False if nothing moved."""
    ids = list(ids)
    step = -1 if delta < 0 else 1
    moved: list[int] = []
    with store.action("Move up" if step < 0 else "Move down") as tx:
        ids = store.resolve_node_ids(ids)
        _require_all_live(tx, ids)
        roots = tx.index.topmost(ids)
        blocked: set[int] = set()
        for r in roots if step < 0 else reversed(roots):
            row = _node(tx, r)
            sibs = _sibling_ids(tx, "node", row["parent_id"])
            j = sibs.index(r) + step
            if not 0 <= j < len(sibs) or sibs[j] in blocked:
                blocked.add(r)
                continue
            _detach(tx, "node", r)
            _attach(tx, "node", r, row["parent_id"], j)
            moved.append(r)
        if moved:
            if step > 0:
                moved.reverse()
            _emit_shift(tx, moved, step)
    return bool(moved)


# =============================================================================
# Checkbox fields (shown beside node names in trees)
# =============================================================================

def checkbox_states(db: Store | Tx, node_id: int,
                    type_cache: dict[int, list[FieldDef]] | None = None) -> list[tuple[FieldDef, bool | str]]:
    """The node's checkbox fields in field order, with state (False = unchecked,
    True = checked, 'cancelled' = cancelled; no value = unchecked). Pass a dict
    as type_cache when rendering many rows."""
    row = db.read_one("SELECT type_id FROM node WHERE id = ?", (node_id,))
    if row is None:
        return []
    tid = row["type_id"]
    if type_cache is not None and tid in type_cache:
        tdefs = type_cache[tid]
    else:
        tdefs = [d for d in T.effective_type_fields(db, tid) if d.kind is Kind.CHECKBOX]
        if type_cache is not None:
            type_cache[tid] = tdefs
    adhoc = [FieldDef.from_row(r) for r in db.read(
        "SELECT * FROM field_def WHERE owner_kind = 'node' AND owner_id = ? AND kind = 'checkbox' "
        "ORDER BY position", (node_id,))]
    defs = tdefs + adhoc
    if not defs:
        return []
    raw = {r["field_def_id"]: r["value_text"] for r in db.read(
        f"SELECT field_def_id, value_text FROM field_value WHERE node_id = ? "
        f"AND field_def_id IN ({','.join('?' * len(defs))})", (node_id, *[d.id for d in defs]))}

    def _state(d: FieldDef) -> bool | str:
        v = raw.get(d.id)
        if v == "true":
            return True
        if v == F.CANCELLED:
            return F.CANCELLED
        return False

    return [(d, _state(d)) for d in defs]


def toggle_checkbox(store: Store, ids: Iterable[int], name: str, *, def_id: int | None = None) -> bool | str:
    """Toggle/cycle the checkbox field `name` on the given nodes (those that have
    it) as one undo step. When `allow_cancelled` is enabled on all targets,
    cycles unchecked -> checked -> cancelled -> unchecked; otherwise toggles
    unchecked <-> checked. Pass `def_id` to require a specific definition,
    such as one chosen in a picker. Returns the new state."""
    ids = list(ids)
    key = name.casefold()
    with store.action(f"Toggle {name}") as tx:
        targets: list[tuple[int, FieldDef, bool | str]] = []
        for nid in ids:
            _require_live(tx, nid)
            for d, st in checkbox_states(tx, nid):
                if d.name.casefold() == key and (def_id is None or d.id == def_id):
                    targets.append((nid, d, st))
        if not targets:
            if def_id is not None:
                raise ValidationError(f"checkbox field {name!r} is no longer available")
            raise ValidationError(f"no checkbox field named {name!r} here")
        if all(st is True for _, _, st in targets):
            new: bool | str = F.CANCELLED if all(d.allow_cancelled for _, d, _ in targets) else False
        elif any(st is False for _, _, st in targets):
            new = True
        else:
            new = False
        for nid, d, st in targets:
            if st != new:
                _write_value(tx, nid, d, new)
                _touch(tx, nid)
                tx.emit_sync("field_value.set", {
                    "node_id": nid, "def_id": d.id,
                    "value": F.canonical_text(d.kind, new), "value_kind": d.kind.value,
                })
        return new


# =============================================================================
# Spreadsheet fields
# =============================================================================

def spreadsheet_fields(db: Store | Tx, node_id: int,
                       type_cache: dict[int, list[FieldDef]] | None = None) -> list[FieldDef]:
    """All `Kind.SPREADSHEET` field definitions on `node_id` in field order."""
    row = db.read_one("SELECT type_id FROM node WHERE id = ?", (node_id,))
    if row is None:
        return []
    tid = row["type_id"]
    if type_cache is not None and tid in type_cache:
        tdefs = type_cache[tid]
    else:
        tdefs = [d for d in T.effective_type_fields(db, tid) if d.kind is Kind.SPREADSHEET]
        if type_cache is not None:
            type_cache[tid] = tdefs
    adhoc = [FieldDef.from_row(r) for r in db.read(
        "SELECT * FROM field_def WHERE owner_kind = 'node' AND owner_id = ? AND kind = 'spreadsheet' "
        "ORDER BY position", (node_id,))]
    return tdefs + adhoc


def update_sheet(store: Store, node_id: int, def_id: int, sheet: Any,
                 label: str = "Edit spreadsheet") -> None:
    """Persist a `Sheet` to a `Kind.SPREADSHEET` field with a descriptive undo label."""
    with store.action(label) as tx:
        _require_live(tx, node_id)
        d = _find_def(node_fields(tx, node_id), def_id)
        if d.kind is not Kind.SPREADSHEET:
            raise ValidationError(f"{d.name!r} is not a spreadsheet field")
        if isinstance(sheet, str):
            sheet = F.parse(d.kind, sheet)
        F.validate(d, sheet)
        pk = {"node_id": node_id, "field_def_id": d.id}
        if tx.get("field_value", pk) is None and not sheet.cells and not sheet.col_widths:
            return
        if _write_value(tx, node_id, d, sheet):
            _touch(tx, node_id)
            if store.is_replica:
                tx.emit_sync("sheet.update", {
                    "node_id": node_id, "def_id": def_id,
                    "sheet_json": sheet.dumps(), "label": label,
                })


# =============================================================================
# Bulk custom (ad-hoc) fields on many nodes
# =============================================================================

def adhoc_field_names(db: Store | Tx, ids: Iterable[int]) -> list[tuple[str, int]]:
    """Custom fields on these nodes: (name, how many of the nodes have it),
    by name (case-insensitive; first spelling kept), most common first."""
    ids = list(ids)
    if not ids:
        return []
    counts: dict[str, list] = {}
    for r in db.read(
            f"SELECT name, owner_id FROM field_def WHERE owner_kind = 'node' "
            f"AND owner_id IN ({','.join('?' * len(ids))}) ORDER BY position", ids):
        e = counts.setdefault(r["name"].casefold(), [r["name"], set()])
        e[1].add(r["owner_id"])
    out = [(name, len(owners)) for name, owners in counts.values()]
    out.sort(key=lambda p: (-p[1], p[0].casefold()))
    return out


def add_adhoc_field_to_many(store: Store, ids: Iterable[int], name: str, kind: Kind | str,
                            value: str | None = None, *, default_currency: str = DEFAULT_CURRENCY,
                            **opts: Any) -> tuple[int, int]:
    """Add the custom field `name` to every node (one undo step), with an
    optional value. Nodes that already have a field of that name (custom or
    from their type) are skipped. Returns (added, skipped)."""
    ids = list(ids)
    added = skipped = 0
    temp_ids: dict[str, int] = {}
    with store.action(f"Add field {name!r} to {_plural(len(ids), 'node')}") as tx:
        for nid in ids:
            _require_live(tx, nid)
            if any(d.name.casefold() == name.strip().casefold() for d in node_fields(tx, nid)):
                skipped += 1
                continue
            did = _add_field_def(tx, "node", nid, name, kind, default_currency, dict(opts))
            temp_ids[str(nid)] = did
            if value is not None and str(value).strip() != "":
                d = _get_def(tx, did)
                v = (
                    value
                    if (d.kind is Kind.NODE_LINK and isinstance(value, int) and not isinstance(value, bool))
                    else F.parse(d.kind, str(value), default_currency=default_currency)
                )
                F.validate(d, v)
                if d.kind is Kind.NODE_LINK and v not in tx.index:
                    raise ValidationError(f"no node #{v}")
                _write_value(tx, nid, d, v)
                if d.kind is Kind.DATETIME:
                    value = F.canonical_text(d.kind, v)
                if d.kind in F.TAG_PARSED_KINDS:
                    _recompute_parsed_tags(tx, nid)
            _touch(tx, nid)
            added += 1
        if not added:
            raise ValidationError(f"every selected node already has a field named {name!r}")
        tx.emit_sync("field_def.bulk_add", {
            "ids": [int(nid) for nid in temp_ids], "name": name, "kind": _parse_kind(kind).value,
            "value": value, "default_currency": default_currency,
            "temp_ids": temp_ids, **_sync_field_opts(tx, did, opts),
        })
    return added, skipped


def delete_adhoc_field_from_many(store: Store, ids: Iterable[int], name: str) -> int:
    """Delete the custom field `name` (and its values) from these nodes, as
    one undo step. Fields from a node's type are not touched. Returns how
    many nodes had it."""
    ids = list(ids)
    key = name.strip().casefold()
    deleted = {}
    with store.action(f"Delete field {name!r} from {_plural(len(ids), 'node')}") as tx:
        for nid in ids:
            _require_live(tx, nid)
            for d in T.own_field_defs(tx, "node", nid):
                if d.name.casefold() == key:
                    _delete_def(tx, d.id)
                    _touch(tx, nid)
                    deleted[nid] = d.id
        if not deleted:
            raise ValidationError(f"no selected node has a custom field named {name!r}")
        tx.emit_sync("field_def.bulk_delete", {
            "ids": list(deleted), "def_ids": list(deleted.values()), "name": name,
        })
    return len(deleted)
