"""Import/export registry (SPEC §16)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from treenode.core import ops
from treenode.core.query import resolve_node_ref
from treenode.core.store import Store, Tx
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
    with _headroom(), store.read_snapshot(sync=True):
        return mod.export(store, roots)


def import_inventory(tx: Tx, start: int = 0) -> tuple[dict[str, list[int]], str]:
    """Pair new IDs in parser order. Detect divergent merges even at equal counts."""
    ids: dict[str, list[int]] = {}
    ordinal: dict[tuple[str, int], int] = {}
    digest = hashlib.sha256()
    for op in tx.ops[start:]:
        if op["op"] != "i" or "id" not in op["row"]:
            continue
        kind, row = op["t"], op["row"]
        entries = ids.setdefault(kind, [])
        ordinal[kind, row["id"]] = len(entries)
        entries.append(row["id"])
        # Local and server IDs differ. Encode references within the import
        # by insertion order instead, including the owner of each checkbox.
        parent = ordinal.get((kind, row.get("parent_id")))
        owner = ordinal.get((row.get("owner_kind"), row.get("owner_id")))
        shape = (kind, row.get("name"), row.get("kind"), parent, owner)
        digest.update(json.dumps(shape, ensure_ascii=False).encode("utf-8"))
    return ids, digest.hexdigest()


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
        start = len(tx.ops)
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
        if store.is_replica:
            payload["import_ids"], payload["import_digest"] = import_inventory(tx, start)
        tx.emit_sync("node.import_text", payload)
        return new_ids


def _process_umask() -> int:
    """Return the process umask without mutating it (Linux /proc, else 0o022)."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith("Umask:"):
                return int(line.split(":", 1)[1].strip(), 8)
    except (OSError, ValueError):
        pass
    return 0o022


def write_text_atomic(path: str | Path, text: str) -> None:
    """Write UTF-8 text atomically via a sibling temp file + fsync + os.replace.

    Follows symlinks so symlinked export destinations stay symlinks, and falls
    back to direct writes for special files (e.g. `/dev/null`, FIFOs). On any
    failure, cleans up the temporary file and leaves any existing target intact.
    """
    dest = Path(path)
    target = Path(os.path.realpath(dest)) if dest.is_symlink() else dest
    try:
        st = target.stat()
    except FileNotFoundError:
        st = None
    if st is not None and not stat.S_ISREG(st.st_mode):
        target.write_text(text, encoding="utf-8")
        return

    existing_mode = stat.S_IMODE(st.st_mode) if st is not None else None
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        mode = existing_mode if existing_mode is not None else (0o666 & ~_process_umask())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def export_file(store: Store, fmt: str | None, path: str | Path,
                roots: list[int] | None = None) -> None:
    resolved_fmt = fmt or guess_format(path)
    payload = export_text(store, resolved_fmt, roots)
    write_text_atomic(path, payload)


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
    resolved_fmt = fmt or guess_format(path)
    try:
        data = Path(path).read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as e:
        raise ValidationError(f"file is not valid UTF-8: {path}") from e
    return import_text(
        store,
        resolved_fmt,
        data,
        parent_id,
        position=position,
        where=where,
        target_id=target_id,
        merge=merge,
        merge_key=merge_key,
        stats=stats,
    )
