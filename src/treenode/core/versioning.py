"""Node snapshots, whole-DB snapshots, per-node subtree branches, and structured diffs.

Design overview:
- Both node snapshots and node branches operate on a node and its entire active
  subtree. Nested branches (a descendant having its own branches) are allowed and
  scoped inside the active parent branch.
- Inactive branches live as hidden/detached rows in SQLite (`node.branch_id`
  pointing to their `node_branch.id`), preserving every descendant's `node.id`
  across switches so bookmarks and external `node_link`s stay intact.
- Node snapshots store lossless JSON payloads in `node_snapshot`.
- Whole-DB snapshots store zlib-compressed base64 JSON payloads in `db_snapshot`
  inside the same `.db` file so everything remains one portable file.
- Every live mutation (create/switch/rename/delete/promote/fork branch,
  restore node snapshot, restore DB snapshot) runs through `store.action(...)`
  and is 100% undoable/redoable.
"""

from __future__ import annotations

import base64
import difflib
import json
import zlib
from dataclasses import dataclass, field
from typing import Any

from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.fields import FieldDef, Kind
from treenode.core.ops import DEFAULT_CURRENCY
from treenode.core.sheet import Sheet
from treenode.core.store import Store, Tx, import_inventory, row_stamp
from treenode.db.schema import ROOT_TYPE_ID, utc_now
from treenode.errors import NameConflictError, NotFoundError, ReadOnlyError, ValidationError

MAIN_BRANCH = "main"


# =============================================================================
# Data transfer objects
# =============================================================================

@dataclass(frozen=True, slots=True)
class BranchInfo:
    id: int
    node_id: int
    name: str
    is_active: bool
    stash_node_id: int | None
    base_snapshot_id: int | None
    created_at: str
    updated_at: str
    node_count: int


@dataclass(frozen=True, slots=True)
class SnapshotInfo:
    id: int
    node_id: int
    label: str
    branch_name: str
    node_count: int
    created_at: str


@dataclass(frozen=True, slots=True)
class DbSnapshotInfo:
    id: int
    label: str
    node_count: int
    created_at: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class SheetCellDiff:
    coord: str
    old_raw: str | None
    new_raw: str | None
    old_display: str | None
    new_display: str | None


@dataclass(frozen=True, slots=True)
class FieldDiff:
    name: str
    kind: str
    old_value: str | None
    new_value: str | None
    sheet_cells: list[SheetCellDiff] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class NodeDiff:
    path: str
    status: str  # "added" | "removed" | "modified"
    old_name: str | None = None
    new_name: str | None = None
    old_type: str | None = None
    new_type: str | None = None
    moved_from: str | None = None
    notes_diff: list[str] = field(default_factory=list)
    tags_added: list[str] = field(default_factory=list)
    tags_removed: list[str] = field(default_factory=list)
    field_diffs: list[FieldDiff] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class SubtreeDiff:
    left_label: str
    right_label: str
    nodes: list[NodeDiff] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.nodes

    def summary(self) -> str:
        if not self.nodes:
            return "No differences"
        added = sum(1 for n in self.nodes if n.status == "added")
        removed = sum(1 for n in self.nodes if n.status == "removed")
        modified = sum(1 for n in self.nodes if n.status == "modified")
        parts = []
        if added:
            parts.append(f"+{added} added")
        if removed:
            parts.append(f"-{removed} removed")
        if modified:
            parts.append(f"~{modified} modified")
        return ", ".join(parts)


@dataclass(frozen=True, slots=True)
class DbDiff:
    snapshot_label: str
    current_label: str
    types_added: list[str]
    types_removed: list[str]
    subtree_diff: SubtreeDiff

    @property
    def is_empty(self) -> bool:
        return not self.types_added and not self.types_removed and self.subtree_diff.is_empty

    def summary(self) -> str:
        parts = []
        if self.types_added:
            parts.append(f"+{len(self.types_added)} type(s)")
        if self.types_removed:
            parts.append(f"-{len(self.types_removed)} type(s)")
        if not self.subtree_diff.is_empty:
            parts.append(self.subtree_diff.summary())
        return ", ".join(parts) if parts else "No differences"


# =============================================================================
# Compression helpers (whole-DB snapshots)
# =============================================================================

def _compress_json(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "gz:" + base64.b64encode(zlib.compress(raw, level=6)).decode("ascii")


def _decompress_json(text: str) -> Any:
    if text.startswith("gz:"):
        raw = zlib.decompress(base64.b64decode(text[3:].encode("ascii")))
        return json.loads(raw.decode("utf-8"))
    return json.loads(text)


# =============================================================================
# Branch lookup helpers
# =============================================================================

def active_branch_name(db: Store | Tx, node_id: int) -> str | None:
    row = db.read_one(
        "SELECT name FROM node_branch WHERE node_id = ? AND is_active = 1", (node_id,)
    )
    return row["name"] if row is not None else None


def active_non_main_branches(db: Store | Tx) -> dict[int, str]:
    """Return {node_id: branch_name} for every node currently checked out on a non-main branch."""
    return {
        r["node_id"]: r["name"]
        for r in db.read(
            "SELECT node_id, name FROM node_branch WHERE is_active = 1 AND name != ?",
            (MAIN_BRANCH,),
        )
    }


def inactive_branch_label(db: Store | Tx, node_id: int) -> str | None:
    """If `node_id` lives inside an inactive branch subtree, return that branch's name."""
    cur: int | None = node_id
    seen: set[int] = set()
    while cur is not None and cur not in seen:
        seen.add(cur)
        row = db.read_one("SELECT parent_id, branch_id FROM node WHERE id = ?", (cur,))
        if row is None:
            return None
        if row["branch_id"] is not None:
            b = db.read_one("SELECT name FROM node_branch WHERE id = ?", (row["branch_id"],))
            return b["name"] if b is not None else "inactive"
        cur = row["parent_id"]
    return None


def _active_children_in_scope(db: Store | Tx, parent_id: int, branch_id: int | None) -> list[int]:
    if branch_id is None:
        rows = db.read(
            "SELECT id FROM node WHERE parent_id = ? AND deleted_at IS NULL "
            "AND branch_id IS NULL AND position >= 0 ORDER BY position, id",
            (parent_id,),
        )
    else:
        rows = db.read(
            "SELECT id FROM node WHERE parent_id = ? AND deleted_at IS NULL "
            "AND branch_id = ? AND position >= 0 ORDER BY position, id",
            (parent_id, branch_id),
        )
    return [r["id"] for r in rows]


def _subtree_ids_in_scope(db: Store | Tx, root_id: int, branch_id: int | None) -> list[int]:
    """Pre-order list of [root_id, ...descendants] belonging to `branch_id`."""
    out: list[int] = []
    stack = [root_id]
    while stack:
        nid = stack.pop()
        out.append(nid)
        kids = _active_children_in_scope(db, nid, branch_id)
        stack.extend(reversed(kids))
    return out


def list_branches(db: Store | Tx, node_id: int) -> list[BranchInfo]:
    rows = db.read(
        "SELECT * FROM node_branch WHERE node_id = ? ORDER BY (name != 'main'), id",
        (node_id,),
    )
    out: list[BranchInfo] = []
    node_row = db.read_one("SELECT branch_id FROM node WHERE id = ?", (node_id,))
    enclosing_bid = node_row["branch_id"] if node_row is not None else None
    for r in rows:
        if r["is_active"]:
            cnt = len(_subtree_ids_in_scope(db, node_id, enclosing_bid))
        elif r["stash_node_id"] is not None:
            cnt = len(_subtree_ids_in_scope(db, r["stash_node_id"], r["id"]))
        else:
            cnt = 0
        out.append(BranchInfo(
            id=r["id"],
            node_id=r["node_id"],
            name=r["name"],
            is_active=bool(r["is_active"]),
            stash_node_id=r["stash_node_id"],
            base_snapshot_id=r["base_snapshot_id"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            node_count=cnt,
        ))
    return out


# =============================================================================
# Subtree serialization & restoration
# =============================================================================

def serialize_subtree(db: Store | Tx, root_id: int,
                      branch_id: int | None = None) -> tuple[dict[str, Any], int]:
    """Serialize `root_id` and its entire subtree within `branch_id` to a lossless dict."""
    if branch_id is None:
        r0 = db.read_one("SELECT branch_id FROM node WHERE id = ?", (root_id,))
        if r0 is None:
            raise NotFoundError(f"node {root_id} not found")
        branch_id = r0["branch_id"]
    count = 0

    def _pack(nid: int) -> dict[str, Any]:
        nonlocal count
        count += 1
        row = db.get("node", nid)
        assert row is not None
        t = T.get_type(db, row["type_id"])
        manual_tags = [
            r["tag"] for r in db.read(
                "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual' ORDER BY tag",
                (nid,),
            )
        ]
        adhoc_defs = []
        for d in T.own_field_defs(db, "node", nid):
            adhoc_defs.append({
                "name": d.name,
                "kind": d.kind.value,
                "position": d.position,
                "options": {k: getattr(d, k) for k in F.OPTION_KEYS},
            })
        values = []
        for v in db.read(
            "SELECT fv.value_text, fv.value_num, fv.currency_code, "
            "fd.name, fd.kind, fd.owner_kind "
            "FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
            "WHERE fv.node_id = ? ORDER BY fd.position, fd.id",
            (nid,),
        ):
            values.append({
                "name": v["name"],
                "kind": v["kind"],
                "is_adhoc": v["owner_kind"] == "node",
                "value_text": v["value_text"],
                "value_num": v["value_num"],
                "currency_code": v["currency_code"],
            })
        kids = [_pack(c) for c in _active_children_in_scope(db, nid, branch_id)]
        return {
            "orig_id": nid,
            "name": row["name"],
            "notes": row["notes"],
            "type_id": row["type_id"],
            "type_name": t.name,
            "manual_tags": manual_tags,
            "adhoc_defs": adhoc_defs,
            "values": values,
            "children": kids,
        }

    return _pack(root_id), count


def _resolve_type_id(tx: Tx, node_data: dict[str, Any]) -> int:
    tid = node_data.get("type_id")
    tname = node_data.get("type_name")
    if tid is not None:
        r = tx.get("type", tid)
        if r is not None and (not tname or r["name"].casefold() == tname.casefold()):
            return tid
    if tname:
        r = tx.read_one("SELECT id FROM type WHERE name = ? COLLATE NOCASE", (tname,))
        if r is not None:
            return r["id"]
    return ROOT_TYPE_ID


def _clear_node_state(tx: Tx, nid: int) -> None:
    for r in tx.read("SELECT * FROM node_tag WHERE node_id = ?", (nid,)):
        tx.delete("node_tag", r)
    for r in tx.read("SELECT * FROM field_value WHERE node_id = ?", (nid,)):
        tx.delete("field_value", r)
    for r in tx.read("SELECT id FROM field_def WHERE owner_kind = 'node' AND owner_id = ?", (nid,)):
        tx.delete("field_def", r["id"])


def _apply_node_data(tx: Tx, nid: int, data: dict[str, Any], id_map: dict[int, int],
                     default_currency: str = DEFAULT_CURRENCY) -> None:
    tid = _resolve_type_id(tx, data)
    tx.update("node", nid, {
        "name": data["name"],
        "notes": data.get("notes", ""),
        "type_id": tid,
        "modified_at": tx.now,
    })
    for r in tx.read("SELECT * FROM node_tag WHERE node_id = ?", (nid,)):
        tx.delete("node_tag", r)
    for r in tx.read("SELECT * FROM field_value WHERE node_id = ?", (nid,)):
        tx.delete("field_value", r)
    for tag in data.get("manual_tags", []):
        pk = {"node_id": nid, "tag": tag, "source": "manual"}
        if tx.get("node_tag", pk) is None:
            tx.insert("node_tag", pk)

    type_defs = {d.name.casefold(): d for d in T.effective_type_fields(tx, tid)}
    existing_adhoc = {d.name.casefold(): d for d in T.own_field_defs(tx, "node", nid)}
    adhoc_by_name: dict[str, FieldDef] = {}
    kept_adhoc_ids: set[int] = set()
    for ad in data.get("adhoc_defs", []):
        key = ad["name"].casefold()
        if key in type_defs or key in adhoc_by_name:
            continue
        opts = ad.get("options") or {}
        old_d = existing_adhoc.get(key)
        if old_d is not None and old_d.kind.value == ad["kind"]:
            tx.update("field_def", old_d.id, {
                "name": ad["name"],
                "position": len(adhoc_by_name),
                **T.def_options_row(opts),
            })
            did = old_d.id
        else:
            did = tx.insert("field_def", {
                "owner_kind": "node",
                "owner_id": nid,
                "name": ad["name"],
                "kind": ad["kind"],
                "position": len(adhoc_by_name),
                **T.def_options_row(opts),
            })
        kept_adhoc_ids.add(did)
        adhoc_by_name[key] = ops._get_def(tx, did)

    for old_d in existing_adhoc.values():
        if old_d.id not in kept_adhoc_ids:
            tx.delete("field_def", old_d.id)

    for v in data.get("values", []):
        key = v["name"].casefold()
        src_kind = Kind(v["kind"])
        dst_def = type_defs.get(key) or adhoc_by_name.get(key)
        raw_val = F.from_storage(src_kind, v["value_text"], v.get("currency_code"))
        if src_kind is Kind.NODE_LINK:
            mapped = id_map.get(int(raw_val), int(raw_val))
            if tx.get("node", mapped) is None:
                continue
            raw_val = mapped
        if dst_def is None:
            # Type field was removed since snapshot: preserve as ad-hoc field!
            did = tx.insert("field_def", {
                "owner_kind": "node",
                "owner_id": nid,
                "name": v["name"],
                "kind": src_kind.value,
                "position": len(adhoc_by_name),
                **T.def_options_row({}),
            })
            dst_def = ops._get_def(tx, did)
            adhoc_by_name[key] = dst_def
        if dst_def.kind is src_kind:
            try:
                F.validate(dst_def, raw_val)
            except ValidationError:
                continue
            ops._write_value(tx, nid, dst_def, raw_val)
        else:
            conv = ops._try_convert(raw_val, src_kind, dst_def, default_currency)
            if conv is not None:
                ops._write_value(tx, nid, dst_def, conv)
    ops._recompute_parsed_tags(tx, nid)


def _collect_all_owned_nodes(tx: Tx, root_ids: list[int]) -> tuple[list[int], list[int]]:
    """Return `(all_node_ids_preorder, all_branch_ids)` recursively including
    every descendant and every inactive branch stash owned by any node in the set."""
    nodes_seen: set[int] = set()
    nodes_order: list[int] = []
    branches_seen: set[int] = set()
    branches_order: list[int] = []
    stack = list(reversed(root_ids))
    while stack:
        nid = stack.pop()
        if nid in nodes_seen:
            continue
        nodes_seen.add(nid)
        nodes_order.append(nid)
        # All children in node table under nid
        kids = [r["id"] for r in tx.read("SELECT id FROM node WHERE parent_id = ? ORDER BY position, id", (nid,))]
        stack.extend(reversed(kids))
        # Any branches owned by nid (and their stashed roots!)
        for br in tx.read("SELECT id, stash_node_id FROM node_branch WHERE node_id = ?", (nid,)):
            if br["id"] not in branches_seen:
                branches_seen.add(br["id"])
                branches_order.append(br["id"])
            if br["stash_node_id"] is not None and br["stash_node_id"] not in nodes_seen:
                stack.append(br["stash_node_id"])
    return nodes_order, branches_order


def hard_delete_subtrees(tx: Tx, root_ids: list[int], *, clear_external_links: bool = True) -> None:
    """Hard-delete `root_ids`, all their descendants, and any nested branches/snapshots
    owned by them in FK-safe, 100% undo-reversible order."""
    if not root_ids:
        return
    doomed_nodes, doomed_branches = _collect_all_owned_nodes(tx, root_ids)
    doomed_set = set(doomed_nodes)
    gone_strs = {str(n) for n in doomed_set}

    if clear_external_links and doomed_set:
        for v in tx.read(
            "SELECT fv.* FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
            "WHERE fd.kind = 'node_link'"
        ):
            if v["value_text"] in gone_strs:
                if tx.get("field_value", v) is not None:
                    tx.delete("field_value", v)

    # 1. Sever branch -> stash/snapshot FKs
    for bid in doomed_branches:
        tx.update("node_branch", bid, {"stash_node_id": None, "base_snapshot_id": None})
    # Also clear base_snapshot_id on any surviving branch referencing a doomed snapshot
    if doomed_nodes:
        snap_ids = [
            r["id"] for r in tx.read(
                f"SELECT id FROM node_snapshot WHERE node_id IN ({','.join('?' * len(doomed_nodes))})",
                doomed_nodes,
            )
        ]
        if snap_ids:
            for br in tx.read(
                f"SELECT id FROM node_branch WHERE base_snapshot_id IN ({','.join('?' * len(snap_ids))})",
                snap_ids,
            ):
                tx.update("node_branch", br["id"], {"base_snapshot_id": None})
    else:
        snap_ids = []

    # 2. Sever node.branch_id -> node_branch FK on doomed nodes
    for nid in doomed_nodes:
        row = tx.get("node", nid)
        if row is not None and row["branch_id"] is not None:
            tx.update("node", nid, {"branch_id": None})

    # 3. Delete doomed node_branch and node_snapshot rows
    for bid in doomed_branches:
        if tx.get("node_branch", bid) is not None:
            tx.delete("node_branch", bid)
    for sid in snap_ids:
        if tx.get("node_snapshot", sid) is not None:
            tx.delete("node_snapshot", sid)

    # 4. Delete child rows and nodes bottom-up (children before parents)
    # Build depth ordering so children are always deleted before parents
    depth: dict[int, int] = {}
    for nid in doomed_nodes:
        d = 0
        p = tx.get("node", nid)["parent_id"] if tx.get("node", nid) else None
        seen: set[int] = {nid}
        while p is not None and p in doomed_set and p not in seen:
            seen.add(p)
            d += 1
            pr = tx.get("node", p)
            p = pr["parent_id"] if pr else None
        depth[nid] = d
    for nid in sorted(doomed_nodes, key=lambda i: (-depth[i], -i)):
        if tx.get("node", nid) is None:
            continue
        for t in tx.read("SELECT * FROM node_tag WHERE node_id = ?", (nid,)):
            tx.delete("node_tag", t)
        for v in tx.read("SELECT * FROM field_value WHERE node_id = ?", (nid,)):
            tx.delete("field_value", v)
        for fd in tx.read("SELECT id FROM field_def WHERE owner_kind = 'node' AND owner_id = ?", (nid,)):
            tx.delete("field_def", fd["id"])
        for b in tx.read("SELECT id FROM bookmark WHERE node_id = ?", (nid,)):
            tx.delete("bookmark", b["id"])
        tx.delete("node", nid)


def _apply_subtree_payload(tx: Tx, target_root_id: int, payload: dict[str, Any],
                           *, branch_id: int | None = None,
                           reuse_ids: bool = True,
                           default_currency: str = DEFAULT_CURRENCY) -> None:
    """Replace `target_root_id` and its subtree (within `branch_id`) with `payload`."""
    if branch_id is None:
        r0 = tx.get("node", target_root_id)
        assert r0 is not None
        branch_id = r0["branch_id"]

    existing_desc = set(_subtree_ids_in_scope(tx, target_root_id, branch_id)) - {target_root_id}
    id_map: dict[int, int] = {}
    if "orig_id" in payload:
        id_map[payload["orig_id"]] = target_root_id

    # Pass 1: Create or reuse node shells (so all target IDs exist for internal node_links!)
    kept: set[int] = {target_root_id}
    nodes_to_fill: list[tuple[int, dict[str, Any]]] = [(target_root_id, payload)]

    def _ensure_children(parent_id: int, kids_data: list[dict[str, Any]]) -> None:
        for pos, child in enumerate(kids_data):
            oid = child.get("orig_id")
            if reuse_ids and oid is not None and oid in existing_desc and oid not in kept:
                cid = oid
                kept.add(cid)
                tx.update("node", cid, {
                    "parent_id": parent_id,
                    "position": pos,
                    "branch_id": branch_id,
                }, always=("parent_id",))
            else:
                tid = _resolve_type_id(tx, child)
                cid = tx.insert("node", {
                    "parent_id": parent_id,
                    "position": pos,
                    "type_id": tid,
                    "name": child["name"],
                    "notes": "",
                    "expanded": 0,
                    "created_at": tx.now,
                    "modified_at": tx.now,
                    "branch_id": branch_id,
                })
                kept.add(cid)
            if oid is not None:
                id_map[oid] = cid
            nodes_to_fill.append((cid, child))
            _ensure_children(cid, child.get("children", []))

    # Temporarily detach any existing children that might be reparented to avoid stale positions
    _ensure_children(target_root_id, payload.get("children", []))

    # Remove old descendants that are no longer in the restored subtree
    removed = [nid for nid in existing_desc if nid not in kept]
    if removed:
        # Only pass topmost removed nodes to hard_delete_subtrees
        rem_set = set(removed)
        top_removed = []
        for nid in removed:
            p = tx.get("node", nid)["parent_id"] if tx.get("node", nid) else None
            if p not in rem_set:
                top_removed.append(nid)
        hard_delete_subtrees(tx, top_removed)

    # Pass 2: Populate every node's fields, tags, notes, and remapped node_links
    for nid, data in nodes_to_fill:
        _apply_node_data(tx, nid, data, id_map, default_currency=default_currency)


# =============================================================================
# Deep cloning helper (with nested branch cloning!)
# =============================================================================

def _clone_subtree_into_stash(tx: Tx, src_root_id: int, dst_branch_id: int) -> int:
    """Clone `src_root_id`'s active subtree (and any nested branches on descendants)
    into a fresh stashed root node with `branch_id = dst_branch_id`."""
    src_row = tx.get("node", src_root_id)
    assert src_row is not None
    src_bid = src_row["branch_id"]

    # Map original node IDs -> cloned node IDs so internal node_links remap cleanly
    id_map: dict[int, int] = {}
    nested_branch_owners: list[tuple[int, int]] = []  # (old_nid, new_nid)

    def _clone_node_shell(old_id: int, parent_id: int | None, pos: int, bid: int | None) -> int:
        r = tx.get("node", old_id)
        assert r is not None
        new_id = tx.insert("node", {
            "parent_id": parent_id,
            "position": pos,
            "type_id": r["type_id"],
            "name": r["name"],
            "notes": r["notes"],
            "expanded": r["expanded"],
            "created_at": tx.now,
            "modified_at": tx.now,
            "branch_id": bid,
        })
        id_map[old_id] = new_id
        return new_id

    def _copy_attrs(old_id: int, new_id: int) -> None:
        def_map: dict[int, int] = {}
        for d in tx.read(
            "SELECT * FROM field_def WHERE owner_kind = 'node' AND owner_id = ? ORDER BY position, id",
            (old_id,),
        ):
            old_did = d.pop("id")
            d["owner_id"] = new_id
            def_map[old_did] = tx.insert("field_def", d)
        for v in tx.read("SELECT * FROM field_value WHERE node_id = ?", (old_id,)):
            fd = tx.get("field_def", v["field_def_id"])
            v2 = dict(v)
            v2["node_id"] = new_id
            v2["field_def_id"] = def_map.get(v["field_def_id"], v["field_def_id"])
            if fd is not None and fd["kind"] == "node_link":
                try:
                    tid = int(v2["value_text"])
                    if tid in id_map:
                        mapped = id_map[tid]
                        v2["value_text"] = str(mapped)
                        v2["value_num"] = float(mapped)
                except ValueError:
                    pass
            tx.insert("field_value", v2)
        for t in tx.read("SELECT * FROM node_tag WHERE node_id = ?", (old_id,)):
            tx.insert("node_tag", dict(t) | {"node_id": new_id})

    def _walk_clone(old_id: int, parent_id: int | None, pos: int,
                    src_scope_bid: int | None, dst_scope_bid: int | None,
                    clone_nested: bool) -> int:
        new_id = _clone_node_shell(old_id, parent_id, pos, dst_scope_bid)
        if clone_nested:
            nested_branch_owners.append((old_id, new_id))
        kids = _active_children_in_scope(tx, old_id, src_scope_bid)
        for i, cid in enumerate(kids):
            _walk_clone(cid, new_id, i, src_scope_bid, dst_scope_bid, clone_nested=True)
        return new_id

    # Clone root (don't copy src_root_id's own branches — we're creating a sibling branch of src_root_id!)
    stash_root = _walk_clone(src_root_id, None, -1, src_bid, dst_branch_id, clone_nested=False)

    # Copy attributes after shells exist so internal node_links map cleanly
    for old_id, new_id in list(id_map.items()):
        _copy_attrs(old_id, new_id)

    # Clone any nested branches owned by cloned descendants
    i = 0
    while i < len(nested_branch_owners):
        old_owner, new_owner = nested_branch_owners[i]
        i += 1
        for br in tx.read("SELECT * FROM node_branch WHERE node_id = ? ORDER BY id", (old_owner,)):
            new_bid = tx.insert("node_branch", {
                "node_id": new_owner,
                "name": br["name"],
                "is_active": br["is_active"],
                "stash_node_id": None,
                "base_snapshot_id": None,
                "created_at": tx.now,
                "updated_at": tx.now,
            })
            if not br["is_active"] and br["stash_node_id"] is not None:
                sub_stash = _clone_subtree_into_stash(tx, br["stash_node_id"], new_bid)
                tx.update("node_branch", new_bid, {"stash_node_id": sub_stash})

    return stash_root


# =============================================================================
# Branch operations
# =============================================================================

def _check_branch_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise ValidationError("branch name cannot be empty")
    if "\n" in name or "\r" in name:
        raise ValidationError("branch name must be a single line")
    return name


def _ensure_main_branch(tx: Tx, node_id: int) -> dict[str, Any]:
    existing = tx.read_one(
        "SELECT * FROM node_branch WHERE node_id = ? AND name = ? COLLATE NOCASE",
        (node_id, MAIN_BRANCH),
    )
    if existing is not None:
        return existing
    bid = tx.insert("node_branch", {
        "node_id": node_id,
        "name": MAIN_BRANCH,
        "is_active": 1,
        "stash_node_id": None,
        "base_snapshot_id": None,
        "created_at": tx.now,
        "updated_at": tx.now,
    })
    row = tx.get("node_branch", bid)
    assert row is not None
    return row


def _swap_root_and_stash(tx: Tx, node_id: int, outgoing_bid: int,
                         target_bid: int, stash_id: int) -> None:
    """In-place swap of live root `node_id` and stashed root `stash_id`."""
    p_row = tx.get("node", node_id)
    s_row = tx.get("node", stash_id)
    assert p_row is not None and s_row is not None
    enclosing_bid = p_row["branch_id"]

    # Gather subtrees BEFORE reparenting
    p_kids = _active_children_in_scope(tx, node_id, enclosing_bid)
    s_kids = _active_children_in_scope(tx, stash_id, target_bid)
    out_desc: list[int] = []
    for k in p_kids:
        out_desc.extend(_subtree_ids_in_scope(tx, k, enclosing_bid))
    in_desc: list[int] = []
    for k in s_kids:
        in_desc.extend(_subtree_ids_in_scope(tx, k, target_bid))

    # 1. Swap node attributes (name, notes, type_id, modified_at)
    tx.update("node", node_id, {
        "name": s_row["name"],
        "notes": s_row["notes"],
        "type_id": s_row["type_id"],
        "modified_at": s_row["modified_at"],
    })
    tx.update("node", stash_id, {
        "name": p_row["name"],
        "notes": p_row["notes"],
        "type_id": p_row["type_id"],
        "modified_at": p_row["modified_at"],
        "branch_id": outgoing_bid,
    })

    # 2. Swap tags on P <-> S
    p_tags = tx.read("SELECT * FROM node_tag WHERE node_id = ?", (node_id,))
    s_tags = tx.read("SELECT * FROM node_tag WHERE node_id = ?", (stash_id,))
    for t in p_tags:
        tx.delete("node_tag", t)
    for t in s_tags:
        tx.delete("node_tag", t)
    for t in p_tags:
        tx.insert("node_tag", dict(t) | {"node_id": stash_id})
    for t in s_tags:
        tx.insert("node_tag", dict(t) | {"node_id": node_id})

    # 3. Swap field values & ad-hoc field defs on P <-> S
    p_vals = tx.read("SELECT * FROM field_value WHERE node_id = ?", (node_id,))
    s_vals = tx.read("SELECT * FROM field_value WHERE node_id = ?", (stash_id,))
    for v in p_vals:
        tx.delete("field_value", v)
    for v in s_vals:
        tx.delete("field_value", v)
    p_defs = tx.read("SELECT id FROM field_def WHERE owner_kind = 'node' AND owner_id = ?", (node_id,))
    s_defs = tx.read("SELECT id FROM field_def WHERE owner_kind = 'node' AND owner_id = ?", (stash_id,))
    for d in p_defs:
        tx.update("field_def", d["id"], {"owner_id": stash_id})
    for d in s_defs:
        tx.update("field_def", d["id"], {"owner_id": node_id})
    for v in p_vals:
        tx.insert("field_value", dict(v) | {"node_id": stash_id})
    for v in s_vals:
        tx.insert("field_value", dict(v) | {"node_id": node_id})

    # 4. Swap direct children and branch_id scopes (preserving every child's node.id!)
    p_kids_set = set(p_kids)
    s_kids_set = set(s_kids)
    for pos, cid in enumerate(p_kids):
        tx.update("node", cid, {"parent_id": stash_id, "position": pos, "branch_id": outgoing_bid},
                  always=("parent_id", "branch_id"))
    for nid in out_desc:
        if nid not in p_kids_set:
            tx.update("node", nid, {"branch_id": outgoing_bid})
    for pos, cid in enumerate(s_kids):
        tx.update("node", cid, {"parent_id": node_id, "position": pos, "branch_id": enclosing_bid},
                  always=("parent_id", "branch_id"))
    for nid in in_desc:
        if nid not in s_kids_set:
            tx.update("node", nid, {"branch_id": enclosing_bid})

    # 5. Flip active/stash pointers on node_branch rows
    tx.update("node_branch", outgoing_bid, {
        "is_active": 0,
        "stash_node_id": stash_id,
        "updated_at": tx.now,
    })
    tx.update("node_branch", target_bid, {
        "is_active": 1,
        "stash_node_id": None,
        "updated_at": tx.now,
    })


def _switch_branch_tx(tx: Tx, node_id: int, target_branch_id: int) -> str:
    target = tx.get("node_branch", target_branch_id)
    if target is None or target["node_id"] != node_id:
        raise NotFoundError("branch not found on this node")
    if target["is_active"]:
        return target["name"]
    active = tx.read_one("SELECT * FROM node_branch WHERE node_id = ? AND is_active = 1", (node_id,))
    if active is None:
        raise ValidationError("no active branch found")
    stash_id = target["stash_node_id"]
    if stash_id is None or tx.get("node", stash_id) is None:
        raise ValidationError(f"branch {target['name']!r} has missing stashed data")
    _swap_root_and_stash(tx, node_id, active["id"], target["id"], stash_id)
    return target["name"]


def create_branch(store: Store, node_id: int, name: str, *,
                  from_snapshot_id: int | None = None,
                  switch: bool = True,
                  default_currency: str = DEFAULT_CURRENCY) -> int:
    """Create a new branch on `node_id` (forking its current subtree or a snapshot).
    If `switch=True`, immediately checks out the new branch as one undoable step."""
    name = _check_branch_name(name)
    with store.action(f"Create branch {name!r}") as tx:
        ops._require_live(tx, node_id)
        had_main = tx.read_one(
            "SELECT id FROM node_branch WHERE node_id = ? AND name = ? COLLATE NOCASE",
            (node_id, MAIN_BRANCH),
        ) is not None
        main_row = _ensure_main_branch(tx, node_id)
        clash = next(
            (r for r in tx.read("SELECT id, name FROM node_branch WHERE node_id = ?", (node_id,))
             if r["name"].casefold() == name.casefold()),
            None,
        )
        if clash is not None:
            raise NameConflictError(f"branch {name!r} already exists on this node")

        base_snap_id: int | None = None
        snap_payload: dict[str, Any] | None = None
        if from_snapshot_id is not None:
            srow = tx.get("node_snapshot", from_snapshot_id)
            if srow is None or srow["node_id"] != node_id:
                raise NotFoundError("snapshot not found on this node")
            base_snap_id = from_snapshot_id
            snap_payload = json.loads(srow["payload"])
        else:
            cur_branch = active_branch_name(tx, node_id) or MAIN_BRANCH
            payload, cnt = serialize_subtree(tx, node_id)
            base_snap_id = tx.insert("node_snapshot", {
                "node_id": node_id,
                "label": f"Base of {name}",
                "branch_name": cur_branch,
                "node_count": cnt,
                "created_at": tx.now,
                "payload": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            })

        new_bid = tx.insert("node_branch", {
            "node_id": node_id,
            "name": name,
            "is_active": 0,
            "stash_node_id": None,
            "base_snapshot_id": base_snap_id,
            "created_at": tx.now,
            "updated_at": tx.now,
        })

        if snap_payload is not None:
            tid = _resolve_type_id(tx, snap_payload)
            stash_id = tx.insert("node", {
                "parent_id": None,
                "position": -1,
                "type_id": tid,
                "name": snap_payload["name"],
                "notes": "",
                "expanded": 0,
                "created_at": tx.now,
                "modified_at": tx.now,
                "branch_id": new_bid,
            })
            _apply_subtree_payload(
                tx, stash_id, snap_payload, branch_id=new_bid, reuse_ids=False,
                default_currency=default_currency,
            )
        else:
            stash_id = _clone_subtree_into_stash(tx, node_id, new_bid)

        tx.update("node_branch", new_bid, {"stash_node_id": stash_id})
        if switch:
            _switch_branch_tx(tx, node_id, new_bid)
        payload_out: dict[str, Any] = {
            "node_id": node_id, "name": name,
            "from_snapshot_id": from_snapshot_id, "switch": switch,
            "temp_id": new_bid,
        }
        if not had_main:
            payload_out["temp_main_id"] = main_row["id"]
        if from_snapshot_id is None and base_snap_id is not None:
            payload_out["temp_base_snapshot_id"] = base_snap_id
        tx.emit_sync("branch.create", payload_out)
        return new_bid


def switch_branch(store: Store, node_id: int, branch_id: int) -> str:
    """Switch `node_id` to `branch_id` (one undoable action). Returns target branch name."""
    target = store.get("node_branch", branch_id)
    label = f"Switch branch to {target['name']!r}" if target else "Switch branch"
    with store.action(label) as tx:
        ops._require_live(tx, node_id)
        bname = _switch_branch_tx(tx, node_id, branch_id)
        tx.emit_sync("branch.switch", {"node_id": node_id, "branch_id": branch_id})
        return bname


def rename_branch(store: Store, branch_id: int, new_name: str) -> None:
    new_name = _check_branch_name(new_name)
    with store.action(f"Rename branch to {new_name!r}") as tx:
        br = tx.get("node_branch", branch_id)
        if br is None:
            raise NotFoundError("branch not found")
        ops._require_live(tx, br["node_id"])
        if br["name"].casefold() == MAIN_BRANCH:
            raise ValidationError(f"cannot rename {MAIN_BRANCH!r}")
        clash = next(
            (r for r in tx.read("SELECT id, name FROM node_branch WHERE node_id = ?", (br["node_id"],))
             if r["id"] != branch_id and r["name"].casefold() == new_name.casefold()),
            None,
        )
        if clash is not None:
            raise NameConflictError(f"branch {new_name!r} already exists on this node")
        tx.update("node_branch", branch_id, {"name": new_name, "updated_at": tx.now})
        tx.emit_sync("branch.rename", {"branch_id": branch_id, "name": new_name})


def delete_branch(store: Store, branch_id: int) -> None:
    """Delete an inactive non-main branch (one undoable step)."""
    br0 = store.get("node_branch", branch_id)
    label = f"Delete branch {br0['name']!r}" if br0 else "Delete branch"
    with store.action(label) as tx:
        start = len(tx.ops)
        br = tx.get("node_branch", branch_id)
        if br is None:
            raise NotFoundError("branch not found")
        nid = br["node_id"]
        ops._require_live(tx, nid)
        if br["is_active"]:
            raise ValidationError("cannot delete the currently active branch — switch branches first")
        if br["name"].casefold() == MAIN_BRANCH:
            raise ValidationError(f"cannot delete {MAIN_BRANCH!r}")
        stash_id = br["stash_node_id"]
        tx.update("node_branch", branch_id, {"stash_node_id": None, "base_snapshot_id": None})
        if stash_id is not None and tx.get("node", stash_id) is not None:
            hard_delete_subtrees(tx, [stash_id])
        tx.delete("node_branch", branch_id)
        # If only 'main' remains and it is active, clean up the implicit main row
        rest = tx.read("SELECT * FROM node_branch WHERE node_id = ?", (nid,))
        if len(rest) == 1 and rest[0]["name"].casefold() == MAIN_BRANCH and rest[0]["is_active"]:
            tx.delete("node_branch", rest[0]["id"])
        tx.emit_sync("branch.delete", {"branch_id": branch_id})


def promote_branch(store: Store, branch_id: int) -> int:
    """Promote `branch_id` to become `main` (auto-snapshotting old `main` first).
    Returns the safety snapshot id of the replaced `main` branch."""
    br0 = store.get("node_branch", branch_id)
    label = f"Promote branch {br0['name']!r} to main" if br0 else "Promote branch to main"
    with store.action(label) as tx:
        start = len(tx.ops)
        br = tx.get("node_branch", branch_id)
        if br is None:
            raise NotFoundError("branch not found")
        nid = br["node_id"]
        ops._require_live(tx, nid)
        if br["name"].casefold() == MAIN_BRANCH:
            raise ValidationError("already on main")
        main_br = tx.read_one(
            "SELECT * FROM node_branch WHERE node_id = ? AND name = ? COLLATE NOCASE",
            (nid, MAIN_BRANCH),
        )
        if main_br is None:
            raise ValidationError("main branch not found")

        # 1. Auto-snapshot old main before replacing it
        if main_br["is_active"]:
            main_payload, cnt = serialize_subtree(tx, nid)
        else:
            assert main_br["stash_node_id"] is not None
            main_payload, cnt = serialize_subtree(tx, main_br["stash_node_id"], main_br["id"])
        safety_snap_id = tx.insert("node_snapshot", {
            "node_id": nid,
            "label": f"Before promoting '{br['name']}' to main",
            "branch_name": MAIN_BRANCH,
            "node_count": cnt,
            "created_at": tx.now,
            "payload": json.dumps(main_payload, ensure_ascii=False, separators=(",", ":")),
        })

        # 2. Make target branch active if not already
        if not br["is_active"]:
            _switch_branch_tx(tx, nid, branch_id)

        # Re-read main_br (it is now definitely inactive with its stash_node_id)
        main_br = tx.get("node_branch", main_br["id"])
        assert main_br is not None and not main_br["is_active"]
        old_main_stash = main_br["stash_node_id"]

        # 3. Promote active target to main & remove old main stash
        tx.update("node_branch", main_br["id"], {
            "is_active": 1,
            "stash_node_id": None,
            "updated_at": tx.now,
        })
        tx.delete("node_branch", branch_id)
        if old_main_stash is not None and tx.get("node", old_main_stash) is not None:
            hard_delete_subtrees(tx, [old_main_stash])

        # Clean up implicit main row if no other branches remain
        rest = tx.read("SELECT * FROM node_branch WHERE node_id = ?", (nid,))
        if len(rest) == 1 and rest[0]["name"].casefold() == MAIN_BRANCH and rest[0]["is_active"]:
            tx.delete("node_branch", rest[0]["id"])
        tx.emit_sync("branch.promote", {
            "branch_id": branch_id, "temp_snapshot_id": safety_snap_id,
        })
        return safety_snap_id


def fork_branch_to_sibling(store: Store, branch_id: int, name: str | None = None, *,
                           default_currency: str = DEFAULT_CURRENCY) -> int:
    """Copy a branch's subtree into a new standalone sibling node right after its owner."""
    br0 = store.get("node_branch", branch_id)
    label = f"Fork branch {br0['name']!r} to sibling" if br0 else "Fork branch to sibling"
    with store.action(label) as tx:
        start = len(tx.ops)
        br = tx.get("node_branch", branch_id)
        if br is None:
            raise NotFoundError("branch not found")
        nid = br["node_id"]
        ops._require_live(tx, nid)
        owner = tx.get("node", nid)
        assert owner is not None
        if br["is_active"]:
            payload, _ = serialize_subtree(tx, nid)
        else:
            assert br["stash_node_id"] is not None
            payload, _ = serialize_subtree(tx, br["stash_node_id"], br["id"])
        if name is not None and name.strip():
            clean_name = name.strip()
            if "\n" in clean_name or "\r" in clean_name:
                raise ValidationError("name must be a single line")
            payload = dict(payload, name=clean_name)
        else:
            safe_br = br["name"].replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
            payload = dict(payload, name=f"{payload['name']} ({safe_br})")
        tid = _resolve_type_id(tx, payload)
        new_id = tx.insert("node", {
            "parent_id": owner["parent_id"],
            "position": -1,
            "type_id": tid,
            "name": payload["name"],
            "notes": "",
            "expanded": 0,
            "created_at": tx.now,
            "modified_at": tx.now,
            "branch_id": None,
        })
        ops._attach(tx, "node", new_id, owner["parent_id"], owner["position"] + 1)
        _apply_subtree_payload(
            tx, new_id, payload, branch_id=None, reuse_ids=False,
            default_currency=default_currency,
        )
        all_nodes = [o["row"]["id"] for o in tx.ops[start:] if o["op"] == "i" and o["t"] == "node"]
        all_defs = [o["row"]["id"] for o in tx.ops[start:] if o["op"] == "i" and o["t"] == "field_def"]
        _, fork_digest = import_inventory(tx, start)
        tx.emit_sync("branch.fork", {
            "branch_id": branch_id, "name": name, "temp_id": new_id,
            "temp_node_ids": all_nodes, "temp_def_ids": all_defs,
            "fork_digest": fork_digest, "default_currency": default_currency,
        })
        return new_id


# =============================================================================
# Node snapshots
# =============================================================================

def create_node_snapshot(store: Store, node_id: int, label: str = "") -> int:
    raw_label = label.strip()
    with store.action(f"Snapshot {raw_label!r}" if raw_label else "Snapshot") as tx:
        final_label = raw_label or f"Snapshot {tx.now[:16].replace('T', ' ')}"
        ops._require_live(tx, node_id)
        bname = active_branch_name(tx, node_id) or MAIN_BRANCH
        payload, cnt = serialize_subtree(tx, node_id)
        sid = tx.insert("node_snapshot", {
            "node_id": node_id,
            "label": final_label,
            "branch_name": bname,
            "node_count": cnt,
            "created_at": tx.now,
            "payload": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        })
        tx.emit_sync("node_snapshot.create", {
            "node_id": node_id, "label": final_label, "temp_id": sid,
        })
        return sid


def list_node_snapshots(db: Store | Tx, node_id: int) -> list[SnapshotInfo]:
    rows = db.read(
        "SELECT id, node_id, label, branch_name, node_count, created_at "
        "FROM node_snapshot WHERE node_id = ? ORDER BY id DESC",
        (node_id,),
    )
    return [
        SnapshotInfo(
            id=r["id"],
            node_id=r["node_id"],
            label=r["label"],
            branch_name=r["branch_name"],
            node_count=r["node_count"],
            created_at=r["created_at"],
        )
        for r in rows
    ]


def delete_node_snapshot(store: Store, snapshot_id: int) -> None:
    s0 = store.get("node_snapshot", snapshot_id)
    label = f"Delete snapshot {s0['label']!r}" if s0 else "Delete snapshot"
    with store.action(label) as tx:
        srow = tx.get("node_snapshot", snapshot_id)
        if srow is None:
            raise NotFoundError("snapshot not found")
        for br in tx.read("SELECT id FROM node_branch WHERE base_snapshot_id = ?", (snapshot_id,)):
            tx.update("node_branch", br["id"], {"base_snapshot_id": None})
        tx.delete("node_snapshot", snapshot_id)
        tx.emit_sync("node_snapshot.delete", {"snapshot_id": snapshot_id})


def restore_node_snapshot(store: Store, snapshot_id: int, *,
                          mode: str = "inplace",
                          branch_name: str | None = None,
                          copy_name: str | None = None,
                          default_currency: str = DEFAULT_CURRENCY) -> int:
    """Restore a node snapshot:
    - `mode='inplace'`: overwrites the node's active subtree (undoable). Returns `node_id`.
    - `mode='branch'`: creates a new branch from the snapshot and switches to it. Returns `branch_id`.
    - `mode='copy'`: creates a new live sibling node from the snapshot. Returns new `node_id`.
    """
    store.sync()
    srow = store.get("node_snapshot", snapshot_id)
    if srow is None:
        raise NotFoundError("snapshot not found")
    nid = srow["node_id"]
    if mode == "branch":
        if branch_name and branch_name.strip():
            bname = branch_name.strip()
        else:
            existing = {b.name.casefold() for b in list_branches(store, nid)}
            base = f"from-{srow['id']}"
            bname = base
            n_try = 2
            while bname.casefold() in existing:
                bname = f"{base}-{n_try}"
                n_try += 1
        return create_branch(
            store, nid, bname, from_snapshot_id=snapshot_id, switch=True,
            default_currency=default_currency,
        )

    if mode == "copy":
        with store.action(f"Restore snapshot {srow['label']!r} as copy") as tx:
            start = len(tx.ops)
            cur_srow = tx.get("node_snapshot", snapshot_id)
            if cur_srow is None:
                raise NotFoundError("snapshot not found")
            nid = cur_srow["node_id"]
            payload = json.loads(cur_srow["payload"])
            ops._require_live(tx, nid)
            owner = tx.get("node", nid)
            assert owner is not None
            if copy_name and copy_name.strip():
                clean_copy = copy_name.strip()
                if "\n" in clean_copy or "\r" in clean_copy:
                    raise ValidationError("name must be a single line")
                payload = dict(payload, name=clean_copy)
            else:
                safe_lbl = cur_srow["label"].replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
                payload = dict(payload, name=f"{payload['name']} ({safe_lbl})")
            tid = _resolve_type_id(tx, payload)
            new_id = tx.insert("node", {
                "parent_id": owner["parent_id"],
                "position": -1,
                "type_id": tid,
                "name": payload["name"],
                "notes": "",
                "expanded": 0,
                "created_at": tx.now,
                "modified_at": tx.now,
                "branch_id": None,
            })
            ops._attach(tx, "node", new_id, owner["parent_id"], owner["position"] + 1)
            _apply_subtree_payload(
                tx, new_id, payload, branch_id=None, reuse_ids=False,
                default_currency=default_currency,
            )
            all_nodes = [o["row"]["id"] for o in tx.ops[start:] if o["op"] == "i" and o["t"] == "node"]
            all_defs = [o["row"]["id"] for o in tx.ops[start:] if o["op"] == "i" and o["t"] == "field_def"]
            tx.emit_sync("node_snapshot.restore", {
                "snapshot_id": snapshot_id, "mode": "copy",
                "copy_name": copy_name, "temp_id": new_id,
                "temp_node_ids": all_nodes, "temp_def_ids": all_defs,
                "default_currency": default_currency,
            })
            return new_id

    if mode == "inplace":
        with store.action(f"Restore snapshot {srow['label']!r}") as tx:
            cur_srow = tx.get("node_snapshot", snapshot_id)
            if cur_srow is None:
                raise NotFoundError("snapshot not found")
            nid = cur_srow["node_id"]
            payload = json.loads(cur_srow["payload"])
            ops._require_live(tx, nid)
            _apply_subtree_payload(
                tx, nid, payload, reuse_ids=True, default_currency=default_currency,
            )
            tx.emit_sync("node_snapshot.restore", {
                "snapshot_id": snapshot_id, "mode": "inplace",
                "default_currency": default_currency,
            })
            return nid

    raise ValidationError(f"unknown restore mode {mode!r}")


# =============================================================================
# Whole-DB snapshots (stored compressed in `db_snapshot` inside the `.db` file)
# =============================================================================

_DB_TABLES = (
    "type", "type_default_tag", "node", "node_tag",
    "field_def", "field_value", "bookmark", "saved_search", "voice_readout",
    "planner_profile", "planner_context", "planner_state",
    "node_snapshot", "node_branch",
)


def _dump_db_payload(db: Store | Tx) -> tuple[dict[str, Any], int]:
    tables = {t: db.read(f"SELECT * FROM \"{t}\"") for t in _DB_TABLES}
    live_count = sum(
        1 for n in tables["node"]
        if n["deleted_at"] is None and n.get("branch_id") is None
    )
    return {"v": 1, "tables": tables}, live_count


def create_db_snapshot(store: Store, label: str = "", *, _emit_sync: bool = True,
                       ts: str | None = None) -> int:
    """Create a compressed whole-DB snapshot stored inside `db_snapshot`.
    Does not disturb the undo/redo stack."""
    if store.readonly:
        raise ReadOnlyError()
    raw_label = label.strip()
    with store._write_transaction():
        store._sync()
        store._check_remote_writable()
        now = row_stamp(ts, utc_now()) if ts else utc_now()
        final_label = raw_label or f"DB Snapshot {now[:16].replace('T', ' ')}"
        payload, live_count = _dump_db_payload(store)
        blob = _compress_json(payload)
        if store.is_replica and not store._suppress_outbox:
            sid = store._alloc_temp_id()
            store.conn.execute(
                "INSERT INTO db_snapshot(id, label, node_count, created_at, payload_gz) VALUES (?, ?, ?, ?, ?)",
                (sid, final_label, live_count, now, blob),
            )
        else:
            cur = store.conn.execute(
                "INSERT INTO db_snapshot(label, node_count, created_at, payload_gz) VALUES (?, ?, ?, ?)",
                (final_label, live_count, now, blob),
            )
            sid = cur.lastrowid
        assert sid is not None
        store._record_sync_row(
            "db_snapshot", "i", {"id": sid},
            {"id": sid, "label": final_label, "node_count": live_count, "created_at": now, "payload_gz": blob},
            ts=now,
        )
        store.record_event(f"DB snapshot {final_label!r}", ts=now)
        if _emit_sync and store.is_replica and not store._suppress_outbox:
            store.enqueue_outbox_op("db_snapshot.create", {"label": final_label, "temp_id": sid}, ts=now)
    store.version += 1
    return sid


def list_db_snapshots(db: Store | Tx) -> list[DbSnapshotInfo]:
    rows = db.read(
        "SELECT id, label, node_count, created_at, LENGTH(payload_gz) AS sz "
        "FROM db_snapshot ORDER BY id DESC"
    )
    return [
        DbSnapshotInfo(
            id=r["id"],
            label=r["label"],
            node_count=r["node_count"],
            created_at=r["created_at"],
            size_bytes=r["sz"] or 0,
        )
        for r in rows
    ]


def delete_db_snapshot(store: Store, snapshot_id: int) -> None:
    if store.readonly:
        raise ReadOnlyError()
    with store._write_transaction():
        store._sync()
        store._check_remote_writable()
        snap_row = store.read_one("SELECT label FROM db_snapshot WHERE id = ?", (snapshot_id,))
        cur = store.conn.execute("DELETE FROM db_snapshot WHERE id = ?", (snapshot_id,))
        if cur.rowcount == 0:
            raise NotFoundError("DB snapshot not found")
        store._record_sync_row("db_snapshot", "d", {"id": snapshot_id}, None)
        lbl = snap_row["label"] if snap_row is not None else f"#{snapshot_id}"
        store.record_event(f"Delete DB snapshot {lbl!r}")
        if store.is_replica and not store._suppress_outbox:
            store.enqueue_outbox_op("db_snapshot.delete", {"snapshot_id": snapshot_id})
    store.version += 1


def _topo_sort_rows(rows: list[dict], parent_col: str) -> list[dict]:
    """Order rows so parents always come before children."""
    by_id = {r["id"]: r for r in rows}
    depth: dict[int, int] = {}
    for r in rows:
        d = 0
        p = r.get(parent_col)
        seen = {r["id"]}
        while p is not None and p in by_id and p not in seen:
            seen.add(p)
            d += 1
            p = by_id[p].get(parent_col)
        depth[r["id"]] = d
    return sorted(rows, key=lambda r: (depth[r["id"]], r["id"]))


def restore_db_snapshot(store: Store, snapshot_id: int, *,
                        auto_snapshot: bool = True, ts: str | None = None) -> int | None:
    """Restore the entire database from `snapshot_id` as ONE undoable action.
    Preserves the `db_snapshot` table itself; if `auto_snapshot=True`, first takes
    a safety DB snapshot and returns its id."""
    if store.readonly:
        raise ReadOnlyError()
    store.sync()
    store._check_remote_writable()
    row = store.read_one("SELECT * FROM db_snapshot WHERE id = ?", (snapshot_id,))
    if row is None:
        raise NotFoundError("DB snapshot not found")
    snap_label = row["label"]
    data = _decompress_json(row["payload_gz"])
    tables: dict[str, list[dict[str, Any]]] = data["tables"]

    safety_id: int | None = None
    if auto_snapshot:
        safety_id = create_db_snapshot(store, f"Before restore: {snap_label}", _emit_sync=False, ts=ts)

    with store.action(f"Restore DB snapshot {snap_label!r}", full_sync_marker=True) as tx:
        restore_payload: dict[str, Any] = {
            "snapshot_id": snapshot_id, "auto_snapshot": auto_snapshot,
        }
        if safety_id is not None:
            restore_payload["temp_safety_id"] = safety_id
        tx.emit_sync("db_snapshot.restore", restore_payload)
        # ---- 1. Clear current database in FK-safe, undo-reversible order ----
        for r in tx.read("SELECT * FROM bookmark"):
            tx.delete("bookmark", r["id"])
        for r in tx.read("SELECT * FROM saved_search"):
            tx.delete("saved_search", r["id"])
        for r in tx.read("SELECT * FROM voice_readout"):
            tx.delete("voice_readout", r["id"])
        for r in tx.read("SELECT * FROM planner_context"):
            tx.delete("planner_context", r["id"])
        for r in tx.read("SELECT * FROM planner_profile"):
            tx.delete("planner_profile", r["id"])
        for r in tx.read("SELECT * FROM planner_state"):
            tx.delete("planner_state", r["key"])
        for r in tx.read("SELECT * FROM node_tag"):
            tx.delete("node_tag", r)
        for r in tx.read("SELECT * FROM field_value"):
            tx.delete("field_value", r)
        # Sever circular FKs between node and node_branch / node_snapshot
        for r in tx.read("SELECT id FROM node_branch"):
            tx.update("node_branch", r["id"], {"stash_node_id": None, "base_snapshot_id": None})
        for r in tx.read("SELECT id FROM node WHERE branch_id IS NOT NULL"):
            tx.update("node", r["id"], {"branch_id": None})
        for r in tx.read("SELECT id FROM node_branch"):
            tx.delete("node_branch", r["id"])
        for r in tx.read("SELECT id FROM node_snapshot"):
            tx.delete("node_snapshot", r["id"])
        # Delete field_def overrides before base defs (topologically safe for any override chain)
        cur_defs = _topo_sort_rows(tx.read("SELECT * FROM field_def"), "overrides_def_id")
        for r in reversed(cur_defs):
            tx.delete("field_def", r["id"])
        # Delete nodes children-before-parents
        cur_nodes = _topo_sort_rows(tx.read("SELECT * FROM node"), "parent_id")
        for r in reversed(cur_nodes):
            tx.delete("node", r["id"])
        for r in tx.read("SELECT * FROM type_default_tag"):
            tx.delete("type_default_tag", r)
        # Clear child_type_id before deleting non-root types
        for r in tx.read("SELECT id FROM type WHERE child_type_id IS NOT NULL"):
            tx.update("type", r["id"], {"child_type_id": None})
        cur_types = _topo_sort_rows(tx.read("SELECT * FROM type"), "parent_id")
        for r in reversed(cur_types):
            if r["id"] != ROOT_TYPE_ID:
                tx.delete("type", r["id"])

        # ---- 2. Restore snapshot rows in FK-safe parent-before-child order ----
        snap_types = _topo_sort_rows(tables.get("type", []), "parent_id")
        type_child_refs: list[tuple[int, int]] = []
        for r in snap_types:
            ct = r.get("child_type_id")
            if ct is not None:
                type_child_refs.append((r["id"], ct))
            r_clean = dict(r, child_type_id=None)
            if r["id"] == ROOT_TYPE_ID:
                changes = {k: v for k, v in r_clean.items() if k != "id"}
                tx.update("type", ROOT_TYPE_ID, changes)
            else:
                tx.insert("type", r_clean)
        for tid, ct in type_child_refs:
            tx.update("type", tid, {"child_type_id": ct})
        for r in tables.get("type_default_tag", []):
            tx.insert("type_default_tag", r)

        # Insert nodes with branch_id=None first, then node_snapshot & node_branch, then wire branch_id/stash!
        snap_nodes = _topo_sort_rows(tables.get("node", []), "parent_id")
        node_branch_refs: list[tuple[int, int]] = []
        for r in snap_nodes:
            bid = r.get("branch_id")
            if bid is not None:
                node_branch_refs.append((r["id"], bid))
            tx.insert("node", dict(r, branch_id=None))

        for r in tables.get("node_snapshot", []):
            tx.insert("node_snapshot", r)

        branch_wire: list[tuple[int, int | None, int | None]] = []
        for r in tables.get("node_branch", []):
            branch_wire.append((r["id"], r.get("stash_node_id"), r.get("base_snapshot_id")))
            tx.insert("node_branch", dict(r, stash_node_id=None, base_snapshot_id=None))
        for nid, bid in node_branch_refs:
            tx.update("node", nid, {"branch_id": bid})
        for bid, stash_id, base_sid in branch_wire:
            if stash_id is not None or base_sid is not None:
                tx.update("node_branch", bid, {
                    "stash_node_id": stash_id,
                    "base_snapshot_id": base_sid,
                })

        # Insert field_defs: base defs before overrides (topologically safe for any override chain)
        snap_defs = _topo_sort_rows(tables.get("field_def", []), "overrides_def_id")
        for r in snap_defs:
            tx.insert("field_def", r)

        for r in tables.get("field_value", []):
            tx.insert("field_value", r)
        for r in tables.get("node_tag", []):
            tx.insert("node_tag", r)
        for r in tables.get("bookmark", []):
            tx.insert("bookmark", r)
        for r in tables.get("saved_search", []):
            tx.insert("saved_search", r)
        for r in tables.get("voice_readout", []):
            tx.insert("voice_readout", r)
        snap_profiles = tables.get("planner_profile") or [{"id": 1, "name": "Default", "position": 0}]
        for r in snap_profiles:
            tx.insert("planner_profile", r)
        for r in tables.get("planner_context", []):
            tx.insert("planner_context", {"profile_id": 1, **r})
        for r in tables.get("planner_state", []):
            tx.insert("planner_state", r)

    return safety_id


# =============================================================================
# Structured diff engine
# =============================================================================

def _flatten_payload(payload: dict[str, Any]) -> list[tuple[tuple[str, ...], str, dict[str, Any]]]:
    """Return list of `(parent_parts, relative_path, node_dict)` in pre-order."""
    out: list[tuple[tuple[str, ...], str, dict[str, Any]]] = []

    def _walk(node: dict[str, Any], parts: tuple[str, ...]) -> None:
        path = "/".join((*parts, node["name"])) if parts else node["name"]
        out.append((parts, path, node))
        child_parts = (*parts, node["name"])
        for ch in node.get("children", []):
            _walk(ch, child_parts)

    _walk(payload, ())
    return out


def _diff_sheet_values(old_raw: str | None, new_raw: str | None) -> list[SheetCellDiff]:
    s1 = Sheet.loads(old_raw) if old_raw else Sheet.empty()
    s2 = Sheet.loads(new_raw) if new_raw else Sheet.empty()
    e1 = s1.evaluate()
    e2 = s2.evaluate()
    coords = sorted(set(s1.cells) | set(s2.cells))
    diffs: list[SheetCellDiff] = []
    for c in coords:
        r1 = s1.cells.get(c)
        r2 = s2.cells.get(c)
        if r1 != r2:
            diffs.append(SheetCellDiff(
                coord=c,
                old_raw=r1,
                new_raw=r2,
                old_display=e1[c].display if c in e1 else None,
                new_display=e2[c].display if c in e2 else None,
            ))
    return diffs


def _format_val_summary(v: dict[str, Any] | None) -> str | None:
    if v is None:
        return None
    kind = Kind(v["kind"])
    parsed = F.from_storage(kind, v["value_text"], v.get("currency_code"))
    return F.format_value(kind, parsed)


def _diff_node_pair(path: str, left: dict[str, Any], right: dict[str, Any],
                    moved_from: str | None = None) -> NodeDiff | None:
    old_name = left["name"] if left["name"] != right["name"] else None
    new_name = right["name"] if left["name"] != right["name"] else None
    old_type = left.get("type_name") if left.get("type_name") != right.get("type_name") else None
    new_type = right.get("type_name") if left.get("type_name") != right.get("type_name") else None

    notes_diff: list[str] = []
    l_notes = left.get("notes", "")
    r_notes = right.get("notes", "")
    if l_notes != r_notes:
        l_lines = l_notes.replace("\r\n", "\n").split("\n") if l_notes != "" else []
        r_lines = r_notes.replace("\r\n", "\n").split("\n") if r_notes != "" else []
        notes_diff = list(difflib.unified_diff(
            l_lines,
            r_lines,
            fromfile="before",
            tofile="after",
            lineterm="",
            n=2,
        ))[2:]  # strip --- / +++ headers

    lt = set(left.get("manual_tags", []))
    rt = set(right.get("manual_tags", []))
    tags_added = sorted(rt - lt)
    tags_removed = sorted(lt - rt)

    lv = {v["name"].casefold(): v for v in left.get("values", [])}
    rv = {v["name"].casefold(): v for v in right.get("values", [])}
    field_diffs: list[FieldDiff] = []
    for k in sorted(set(lv) | set(rv)):
        a = lv.get(k)
        b = rv.get(k)
        if a is not None and b is not None and a["kind"] == b["kind"] and a["value_text"] == b["value_text"] and a.get("currency_code") == b.get("currency_code"):
            continue
        fname = (b or a)["name"]
        fkind = (b or a)["kind"]
        cells: list[SheetCellDiff] = []
        if fkind == Kind.SPREADSHEET.value:
            cells = _diff_sheet_values(
                a["value_text"] if a and a["kind"] == fkind else None,
                b["value_text"] if b and b["kind"] == fkind else None,
            )
            if not cells and a is not None and b is not None and a["kind"] == b["kind"]:
                continue
        field_diffs.append(FieldDiff(
            name=fname,
            kind=fkind,
            old_value=_format_val_summary(a),
            new_value=_format_val_summary(b),
            sheet_cells=cells,
        ))

    if not (old_name or old_type or moved_from or notes_diff or tags_added or tags_removed or field_diffs):
        return None
    return NodeDiff(
        path=path,
        status="modified",
        old_name=old_name,
        new_name=new_name,
        old_type=old_type,
        new_type=new_type,
        moved_from=moved_from,
        notes_diff=notes_diff,
        tags_added=tags_added,
        tags_removed=tags_removed,
        field_diffs=field_diffs,
    )


def diff_subtrees(left: dict[str, Any], right: dict[str, Any], *,
                  left_label: str = "before", right_label: str = "after") -> SubtreeDiff:
    """Compare two serialized subtree payloads (root + all descendants)."""
    left_flat = _flatten_payload(left)
    right_flat = _flatten_payload(right)

    # Match root-to-root first, then descendants by orig_id, then by relative path
    diffs: list[NodeDiff] = []
    root_diff = _diff_node_pair(right_flat[0][1], left_flat[0][2], right_flat[0][2])
    if root_diff is not None:
        diffs.append(root_diff)

    left_rest = left_flat[1:]
    right_rest = right_flat[1:]

    # Strip root prefix for cleaner relative child paths (preserving actual parent tuple)
    l_items = [(par[1:], "/".join((*par[1:], n["name"])) if par[1:] else n["name"], n) for par, _, n in left_rest]
    r_items = [(par[1:], "/".join((*par[1:], n["name"])) if par[1:] else n["name"], n) for par, _, n in right_rest]

    l_by_id = {n["orig_id"]: (i, par, p, n) for i, (par, p, n) in enumerate(l_items) if n.get("orig_id") is not None}
    l_by_path: dict[tuple[tuple[str, ...], str], list[tuple[int, tuple[str, ...], str, dict]]] = {}
    for i, (par, p, n) in enumerate(l_items):
        l_by_path.setdefault((par, n["name"]), []).append((i, par, p, n))

    matched_l: set[int] = set()
    matched_r: set[int] = set()
    pairs: list[tuple[int, tuple[str, ...], str, dict, tuple[str, ...], str, dict]] = []

    # 1. Match by orig_id
    for ri, (rpar, rp, rn) in enumerate(r_items):
        oid = rn.get("orig_id")
        if oid is not None and oid in l_by_id:
            li, lpar, lp, ln = l_by_id[oid]
            if li not in matched_l:
                matched_l.add(li)
                matched_r.add(ri)
                pairs.append((ri, lpar, lp, ln, rpar, rp, rn))

    # 2. Match remaining by exact relative parent tuple + name
    for ri, (rpar, rp, rn) in enumerate(r_items):
        if ri in matched_r:
            continue
        for li, lpar, lp, ln in l_by_path.get((rpar, rn["name"]), ()):
            if li not in matched_l:
                matched_l.add(li)
                matched_r.add(ri)
                pairs.append((ri, lpar, lp, ln, rpar, rp, rn))
                break

    pairs.sort(key=lambda x: x[0])
    for _, lpar, lp, ln, rpar, rp, rn in pairs:
        moved_from = lp if lpar != rpar else None
        nd = _diff_node_pair(rp, ln, rn, moved_from=moved_from)
        if nd is not None:
            diffs.append(nd)

    for ri, (_, rp, rn) in enumerate(r_items):
        if ri not in matched_r:
            diffs.append(NodeDiff(path=rp, status="added", new_name=rn["name"]))

    for li, (_, lp, ln) in enumerate(l_items):
        if li not in matched_l:
            diffs.append(NodeDiff(path=lp, status="removed", old_name=ln["name"]))

    return SubtreeDiff(left_label=left_label, right_label=right_label, nodes=diffs)


def diff_node_snapshot(store: Store, snapshot_id: int) -> SubtreeDiff:
    srow = store.get("node_snapshot", snapshot_id)
    if srow is None:
        raise NotFoundError("snapshot not found")
    nid = srow["node_id"]
    if not store.index.is_live(nid):
        raise NotFoundError("node is not in the tree")
    snap_payload = json.loads(srow["payload"])
    cur_payload, _ = serialize_subtree(store, nid)
    cur_br = active_branch_name(store, nid) or MAIN_BRANCH
    return diff_subtrees(
        snap_payload,
        cur_payload,
        left_label=f"snapshot '{srow['label']}'",
        right_label=f"current ({cur_br})",
    )


def diff_branches(store: Store, node_id: int, left_branch_id: int, right_branch_id: int) -> SubtreeDiff:
    lb = store.get("node_branch", left_branch_id)
    rb = store.get("node_branch", right_branch_id)
    if lb is None or rb is None or lb["node_id"] != node_id or rb["node_id"] != node_id:
        raise NotFoundError("branch not found on this node")

    def _branch_payload(br: dict) -> dict[str, Any]:
        if br["is_active"]:
            p, _ = serialize_subtree(store, node_id)
            return p
        assert br["stash_node_id"] is not None
        p, _ = serialize_subtree(store, br["stash_node_id"], br["id"])
        return p

    return diff_subtrees(
        _branch_payload(lb),
        _branch_payload(rb),
        left_label=f"branch '{lb['name']}'",
        right_label=f"branch '{rb['name']}'",
    )


def _virtual_root_from_db_tables(tables: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Pack live tree from a raw DB table dump into a virtual root payload for diffing."""
    types_by_id = {t["id"]: t["name"] for t in tables.get("type", [])}
    defs_by_id = {d["id"]: d for d in tables.get("field_def", [])}
    live_nodes = [
        n for n in tables.get("node", [])
        if n.get("deleted_at") is None and n.get("branch_id") is None and n.get("position", 0) >= 0
    ]
    by_parent: dict[int | None, list[dict]] = {}
    for n in live_nodes:
        by_parent.setdefault(n["parent_id"], []).append(n)
    for kids in by_parent.values():
        kids.sort(key=lambda r: (r["position"], r["id"]))

    tags_by_node: dict[int, list[str]] = {}
    for r in tables.get("node_tag", []):
        if r["source"] == "manual":
            tags_by_node.setdefault(r["node_id"], []).append(r["tag"])
    vals_by_node: dict[int, list[dict]] = {}
    for v in tables.get("field_value", []):
        fd = defs_by_id.get(v["field_def_id"])
        if fd is None:
            continue
        vals_by_node.setdefault(v["node_id"], []).append({
            "name": fd["name"],
            "kind": fd["kind"],
            "is_adhoc": fd["owner_kind"] == "node",
            "value_text": v["value_text"],
            "value_num": v.get("value_num"),
            "currency_code": v.get("currency_code"),
        })

    def _pack(n: dict) -> dict[str, Any]:
        return {
            "orig_id": n["id"],
            "name": n["name"],
            "notes": n.get("notes", ""),
            "type_id": n["type_id"],
            "type_name": types_by_id.get(n["type_id"], "Node"),
            "manual_tags": sorted(tags_by_node.get(n["id"], [])),
            "adhoc_defs": [],
            "values": vals_by_node.get(n["id"], []),
            "children": [_pack(c) for c in by_parent.get(n["id"], [])],
        }

    return {
        "orig_id": -1,
        "name": "(root)",
        "notes": "",
        "type_id": ROOT_TYPE_ID,
        "type_name": "Node",
        "manual_tags": [],
        "adhoc_defs": [],
        "values": [],
        "children": [_pack(c) for c in by_parent.get(None, [])],
    }


def diff_db_snapshot(store: Store, snapshot_id: int) -> DbDiff:
    row = store.read_one("SELECT * FROM db_snapshot WHERE id = ?", (snapshot_id,))
    if row is None:
        raise NotFoundError("DB snapshot not found")
    snap_tables = _decompress_json(row["payload_gz"])["tables"]
    cur_payload, _ = _dump_db_payload(store)
    cur_tables = cur_payload["tables"]

    old_types = {t["name"] for t in snap_tables.get("type", [])}
    new_types = {t["name"] for t in cur_tables.get("type", [])}
    sdiff = diff_subtrees(
        _virtual_root_from_db_tables(snap_tables),
        _virtual_root_from_db_tables(cur_tables),
        left_label=f"DB snapshot '{row['label']}'",
        right_label="current DB",
    )
    return DbDiff(
        snapshot_label=row["label"],
        current_label="current DB",
        types_added=sorted(new_types - old_types),
        types_removed=sorted(old_types - new_types),
        subtree_diff=sdiff,
    )


def format_diff_lines(diff: SubtreeDiff) -> list[tuple[str, str]]:
    """Format a `SubtreeDiff` into `(line_text, rich_style)` tuples for TUI rendering."""
    lines: list[tuple[str, str]] = [
        (f"Comparing: {diff.left_label}  →  {diff.right_label}", "bold cyan"),
        (f"Summary:   {diff.summary()}", "dim"),
        ("", ""),
    ]
    if diff.is_empty:
        lines.append(("  (identical — no changes)", "dim italic"))
        return lines

    for nd in diff.nodes:
        if nd.status == "added":
            lines.append((f"+ [added]   {nd.path}", "bold green"))
            continue
        if nd.status == "removed":
            lines.append((f"- [removed] {nd.path}", "bold red"))
            continue
        lines.append((f"~ [changed] {nd.path}", "bold yellow"))
        if nd.old_name is not None:
            lines.append((f"    Name: {nd.old_name!r} → {nd.new_name!r}", "yellow"))
        if nd.old_type is not None:
            lines.append((f"    Type: {nd.old_type} → {nd.new_type}", "yellow"))
        if nd.moved_from is not None:
            lines.append((f"    Moved from: {nd.moved_from}", "cyan"))
        if nd.tags_added:
            lines.append(("    Tags +: " + " ".join("#" + t for t in nd.tags_added), "green"))
        if nd.tags_removed:
            lines.append(("    Tags -: " + " ".join("#" + t for t in nd.tags_removed), "red"))
        for fd in nd.field_diffs:
            if fd.sheet_cells:
                lines.append((f"    Sheet {fd.name}:", "cyan"))
                for sc in fd.sheet_cells:
                    o = f"{sc.old_raw} [{sc.old_display}]" if sc.old_raw is not None else "(empty)"
                    n = f"{sc.new_raw} [{sc.new_display}]" if sc.new_raw is not None else "(empty)"
                    lines.append((f"      {sc.coord}: {o} → {n}", "yellow"))
            else:
                o = fd.old_value if fd.old_value is not None else "(empty)"
                n = fd.new_value if fd.new_value is not None else "(empty)"
                lines.append((f"    Field {fd.name}: {o} → {n}", "yellow"))
        if nd.notes_diff:
            lines.append(("    Notes:", "cyan"))
            for ln in nd.notes_diff:
                st = "green" if ln.startswith("+") else ("red" if ln.startswith("-") else "dim")
                lines.append(("      " + ln, st))
        lines.append(("", ""))
    return lines
