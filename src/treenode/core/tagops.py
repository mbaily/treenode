"""Tag browser support: listing and rename/merge (SPEC §15)."""

from collections.abc import Callable, Iterable

from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.store import Store
from treenode.core.tags import normalize_tag, rewrite_tags


def all_tags(store: Store, node_ids: Iterable[int] | None = None) -> dict[str, int]:
    """Every effective tag on live nodes (or only those in `node_ids` when given)
    -> number of nodes carrying it."""
    idx = store.index
    if node_ids is None:
        scope = set(idx.walk())
    else:
        scope = {i for i in node_ids if idx.is_live(i)}
    if not scope:
        return {}
    holders: dict[str, set[int]] = {}
    for r in store.read("SELECT DISTINCT node_id, tag FROM node_tag"):
        if r["node_id"] in scope:
            holders.setdefault(r["tag"], set()).add(r["node_id"])
    type_tags = {t.id: T.default_tags(store, t.id) for t in T.all_types(store)}
    if any(type_tags.values()):
        for nid in scope:
            for tag in type_tags[idx.get(nid).type_id]:
                holders.setdefault(tag, set()).add(nid)
    return {t: len(n) for t, n in sorted(holders.items())}


def rename_tag(store: Store, old: str, new: str, include_nested: bool = True, *,
               wins: Callable[[str], bool] | None = None) -> int:
    """Rename (or merge into an existing) tag everywhere: manual tags, type
    default tags and occurrences in source text. With include_nested,
    `old/x` becomes `new/x` too. Returns the number of nodes changed.

    `wins(lww_key)` (sync replay) limits the rename to rows the rename still
    wins: a tag added or text edited after it by another writer is kept."""
    old, new = normalize_tag(old), normalize_tag(new)
    if old == new:
        return 0
    ok = wins or (lambda _key: True)

    def mapping(tag: str) -> str | None:
        if tag == old:
            return new
        if include_nested and tag.startswith(old + "/"):
            return new + tag[len(old):]
        return None

    changed: set[int] = set()
    with store.action(f"Rename #{old} to #{new}") as tx:
        for r in tx.read("SELECT * FROM node_tag WHERE source = 'manual'"):
            to = mapping(r["tag"])
            if to is None or not ok(f"ntag:{r['node_id']}:{r['tag']}"):
                continue
            tx.delete("node_tag", r)
            pk = {"node_id": r["node_id"], "tag": to, "source": "manual"}
            if tx.get("node_tag", pk) is None:
                tx.insert("node_tag", pk)
            changed.add(r["node_id"])
        for r in tx.read("SELECT * FROM type_default_tag"):
            to = mapping(r["tag"])
            if to is None or not ok(f"ttag:{r['type_id']}:{r['tag']}"):
                continue
            tx.delete("type_default_tag", r)
            pk = {"type_id": r["type_id"], "tag": to}
            if tx.get("type_default_tag", pk) is None:
                tx.insert("type_default_tag", pk)
        # rewrite source text of nodes that have a matching parsed tag
        parsed = {r["node_id"] for r in tx.read(
            "SELECT node_id, tag FROM node_tag WHERE source = 'parsed'")
            if mapping(r["tag"]) is not None}
        kinds = [k.value for k in F.TAG_PARSED_KINDS]
        for nid in sorted(parsed):
            node = tx.get("node", nid)
            assert node is not None
            upd = {}
            touched = wins is None
            for col in ("name", "notes"):
                if not ok(f"node:{nid}:{col}"):
                    continue
                text = rewrite_tags(node[col], mapping)
                if text != node[col]:
                    upd[col] = text
            if upd:
                tx.update("node", nid, upd)
            for v in tx.read(
                    "SELECT fv.* FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
                    f"WHERE fv.node_id = ? AND fd.kind IN ({','.join('?' * len(kinds))})",
                    (nid, *kinds)):
                if not ok(f"fv:{nid}:{v['field_def_id']}"):
                    continue
                text = rewrite_tags(v["value_text"], mapping)
                if text != v["value_text"]:
                    tx.update("field_value", v, {"value_text": text})
                    touched = True
            if not (touched or upd):
                continue
            ops._touch(tx, nid)
            ops._recompute_parsed_tags(tx, nid)
            changed.add(nid)
        if tx.ops:
            tx.emit_sync("tag.rename", {
                "old": old, "new": new, "include_nested": include_nested,
            })
    return len(changed)
