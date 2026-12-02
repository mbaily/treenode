"""Import/export registry (SPEC §16)."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from treenode.core import ops
from treenode.core.query import resolve_node_ref
from treenode.core.store import Store
from treenode.errors import NotFoundError, ValidationError
from treenode.io import csv_io, json_io, jsonl_io, markdown, opml, text

FORMATS = {
    "json": json_io,
    "jsonl": jsonl_io,
    "opml": opml,
    "md": markdown,
    "csv": csv_io,
    "txt": text,
}
_EXT = {
    ".json": "json",
    ".jsonl": "jsonl",
    ".ndjson": "jsonl",
    ".opml": "opml",
    ".xml": "opml",
    ".md": "md",
    ".markdown": "md",
    ".csv": "csv",
    ".txt": "txt",
}

PLACEMENTS = ("child", "below", "above", "top")
MAX_DEPTH = 20_000


@contextmanager
def _headroom() -> Iterator[None]:
    """Deep trees recurse in the XML/JSON (de)serialisers: allow more frames."""
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(max(old, MAX_DEPTH * 3))
    try:
        yield
    except RecursionError:
        raise ValidationError("tree is too deep for this format") from None
    finally:
        sys.setrecursionlimit(old)


def _module(fmt: str):
    try:
        return FORMATS[fmt]
    except KeyError:
        raise ValidationError(f"unknown format {fmt!r} (use {', '.join(FORMATS)})") from None


def guess_format(path: str | Path) -> str:
    try:
        return _EXT[Path(path).suffix.lower()]
    except KeyError:
        raise ValidationError(f"cannot tell format of {path}; give one of {', '.join(FORMATS)}") from None


def resolve_target(store: Store, ref: str) -> int:
    """Resolve a target node reference (`#ID`, integer ID, or slash path / unique name)."""
    s = ref.strip()
    if not s:
        raise ValidationError("target node reference cannot be empty")
    if s.startswith("#") and s[1:].lstrip("-").isdigit() and s[1:] != "-":
        nid = int(s[1:])
        if not store.index.is_live(nid):
            raise NotFoundError(f"node #{nid} is not in the tree")
        return nid
    hits = resolve_node_ref(store, s)
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        paths = ", ".join(store.index.path(i) for i in hits[:5])
        raise ValidationError(f"ambiguous target {ref!r} — matches: {paths} (use full path or #ID)")
    if s.lstrip("-").isdigit() and s != "-":
        nid = int(s)
        if store.index.is_live(nid):
            return nid
    raise NotFoundError(f"target node {ref!r} not found")


def _placement_target(
    store: Store,
    parent_id: int | None,
    position: int | None,
    where: str | None,
    target_id: int | None,
) -> tuple[int | None, int | None]:
    if where is None:
        return parent_id, position
    if where not in PLACEMENTS:
        raise ValidationError(f"unknown placement {where!r} (use {', '.join(PLACEMENTS)})")
    if where == "top":
        return None, None
    anchor = target_id if target_id is not None else parent_id
    if anchor is None:
        return None, None
    if not store.index.is_live(anchor):
        raise NotFoundError(f"node #{anchor} is not in the tree")
    if where == "child":
        return anchor, None
    e = store.index.get(anchor)
    return e.parent_id, e.position + (1 if where == "below" else 0)


def export_text(store: Store, fmt: str, roots: list[int] | None = None) -> str:
    """Export the whole tree (roots=None) or the given subtrees."""
    mod = _module(fmt)
    with _headroom():
        return mod.export(store, roots)


def import_text(
    store: Store,
    fmt: str,
    data: str,
    parent_id: int | None = None,
    *,
    position: int | None = None,
    where: str | None = None,
    target_id: int | None = None,
    merge: bool = False,
    merge_key: str | None = None,
    stats: dict[str, int] | None = None,
) -> list[int]:
    """Import nodes into the store as one undo group. Returns the top-level
    imported/matched node ids."""
    mod = _module(fmt)
    if (merge or merge_key) and fmt not in ("json", "jsonl"):
        raise ValidationError("--merge is only supported for json and jsonl formats")
    data = data.removeprefix("\ufeff")  # byte-order mark (e.g. Excel CSV)
    label = f"Merge {fmt}" if (merge or merge_key) else f"Import {fmt}"
    with _headroom(), store.action(label) as tx:
        dst_parent, dst_pos = _placement_target(store, parent_id, position, where, target_id)
        with tx.suppress_sync():
            if fmt in ("json", "jsonl"):
                new_ids = mod.import_(
                    tx, data, dst_parent,
                    position=dst_pos, merge=merge, merge_key=merge_key, stats=stats,
                )
            else:
                new_ids = mod.import_(tx, data, dst_parent)
                if dst_pos is not None and new_ids:
                    # Reposition the newly created top-level nodes consecutively at dst_pos
                    cur_pos = dst_pos
                    for nid in new_ids:
                        ops._detach(tx, "node", nid)
                        ops._attach(tx, "node", nid, dst_parent, cur_pos)
                        cur_pos += 1
                if stats is not None:
                    stats["created"] = stats.get("created", 0) + len(new_ids)
                    stats.setdefault("updated", 0)
        payload: dict[str, object] = {"fmt": fmt, "text": data, "parent_id": parent_id}
        if position is not None:
            payload["position"] = position
        if where is not None:
            payload["where"] = where
        if target_id is not None:
            payload["target_id"] = target_id
        if merge:
            payload["merge"] = True
        if merge_key is not None:
            payload["merge_key"] = merge_key
        tx.emit_sync("node.import_text", payload)
        return new_ids


def export_file(store: Store, fmt: str | None, path: str | Path,
                roots: list[int] | None = None) -> None:
    Path(path).write_text(export_text(store, fmt or guess_format(path), roots), encoding="utf-8")


def import_file(
    store: Store,
    fmt: str | None,
    path: str | Path,
    parent_id: int | None = None,
    *,
    position: int | None = None,
    where: str | None = None,
    target_id: int | None = None,
    merge: bool = False,
    merge_key: str | None = None,
    stats: dict[str, int] | None = None,
) -> list[int]:
    data = Path(path).read_text(encoding="utf-8-sig")
    return import_text(
        store,
        fmt or guess_format(path),
        data,
        parent_id,
        position=position,
        where=where,
        target_id=target_id,
        merge=merge,
        merge_key=merge_key,
        stats=stats,
    )
