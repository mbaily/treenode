"""Full-fidelity JSON: types (with fields, overrides, default tags), nodes
(with fields, manual tags, notes, timestamps), bookmarks and saved searches.
Types are matched by name on import; missing ones are created."""

import json
from typing import Any

from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.store import Store, Tx
from treenode.errors import NotFoundError, TreenodeError, ValidationError
from treenode.io.common import Snapshot, add_manual, export_roots

FORMAT = "treenode"
VERSION = 1


def _opts(d: F.FieldDef) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in F.OPTION_KEYS:
        v = getattr(d, k)
        if k in ("required", "allow_cancelled"):
            if v:
                out[k] = True
        elif v is not None:
            out[k] = v
    return out


def export(store: Store, roots: list[int] | None = None) -> str:
    types = []
    stack = list(reversed(T.child_types(store, None)))
    while stack:  # pre-order so parents precede children
        t = stack.pop()
        stack.extend(reversed(T.child_types(store, t.id)))
        if t.builtin:
            continue
        own = T.own_field_defs(store, "type", t.id)
        types.append({
            "name": t.name,
            "parent": T.get_type(store, t.parent_id).name if t.parent_id else None,
            "icon": t.icon, "color": t.color,
            "child_type": T.get_type(store, t.child_type_id).name if t.child_type_id else None,
            "default_tags": T.own_default_tags(store, t.id),
            "fields": [{"name": d.name, "kind": d.kind.value, **_opts(d)}
                       for d in own if d.overrides_def_id is None],
            "overrides": [{"field": d.name, **_opts(d)} for d in own if d.overrides_def_id],
        })

    root_ids = export_roots(store, roots)
    snap = Snapshot(store)

    def node(nid: int) -> dict:
        row = snap.nodes[nid]
        fl = []
        for d, value in snap.field_values(nid):
            f: dict[str, Any] = {"name": d.name, "kind": d.kind.value,
                                 "value": F.canonical_text(d.kind, value)}
            if d.is_adhoc:
                f["adhoc"] = True
                f.update(_opts(d))
            fl.append(f)
        return {
            "ref": nid, "name": row["name"], "type": snap.type_name(row["type_id"]),
            "notes": row["notes"], "tags": snap.tags.get(nid, []),
            "expanded": bool(row["expanded"]), "created_at": row["created_at"],
            "modified_at": row["modified_at"], "fields": fl,
            "children": [node(c) for c in store.index.children(nid)],
        }

    exported = set()
    for r in root_ids:
        exported.update(store.index.walk(r, include_root=True))
    doc = {
        "format": FORMAT, "version": VERSION, "types": types,
        "nodes": [node(r) for r in root_ids],
        "bookmarks": [{"letter": b["letter"], "name": b["name"], "node": b["node_id"]}
                      for b in store.read("SELECT * FROM bookmark ORDER BY position")
                      if b["node_id"] in exported],
        "saved_searches": [{"name": s["name"], "query": s["query"],
                            **({"pinned": True} if s.get("pinned") else {})}
                           for s in store.read("SELECT * FROM saved_search ORDER BY position")],
    }
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def import_(tx: Tx, text: str, parent_id: int | None) -> list[int]:
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValidationError(f"invalid JSON: {e}") from e
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValidationError("not a treenode JSON export")
    try:
        if doc.get("version", 0) > VERSION:
            raise ValidationError("JSON export is from a newer version")
        return _import_doc(tx, doc, parent_id)
    except TreenodeError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError, IndexError) as e:
        # valid JSON, wrong shape (a missing "name", a list where an object goes...)
        raise ValidationError(f"malformed treenode JSON export ({type(e).__name__}: {e})") from None


def _import_doc(tx: Tx, doc: dict, parent_id: int | None) -> list[int]:
    store = tx.store

    # ---- types --------------------------------------------------------------
    created: list[dict] = []
    for t in doc.get("types", []):
        try:
            T.find_type(tx, t["name"])
            continue
        except NotFoundError:
            pass
        try:
            parent = T.find_type(tx, t["parent"]).id if t.get("parent") else 1
        except NotFoundError:
            parent = 1
        tid = ops.create_type(store, t["name"], parent, icon=t.get("icon"), color=t.get("color"))
        if t.get("default_tags"):
            ops.set_type_default_tags(store, tid, t["default_tags"])
        for f in t.get("fields", []):
            opts = {k: f[k] for k in F.OPTION_KEYS if k in f}
            ops._add_field_def(tx, "type", tid, f["name"], f["kind"], ops.DEFAULT_CURRENCY, opts)
        created.append(t | {"id": tid})
    for t in created:
        if t.get("child_type"):
            try:
                ops.set_type_child_type(store, t["id"], T.find_type(tx, t["child_type"]).id)
            except NotFoundError:
                pass
        eff = {d.name.casefold(): d for d in T.effective_type_fields(tx, t["id"])}
        for o in t.get("overrides", []):
            base = eff.get(o["field"].casefold())
            if base is not None and base.owner_id != t["id"]:
                ops.set_field_override(store, t["id"], base.id,
                                       **{k: o[k] for k in F.OPTION_KEYS if k in o})

    # ---- nodes --------------------------------------------------------------
    ref_map: dict[Any, int] = {}
    links: list[tuple[int, F.FieldDef, str]] = []
    new_ids: list[int] = []

    def put_value(nid: int, f: dict) -> None:
        try:
            src_kind = F.Kind(f["kind"])
        except (KeyError, ValueError) as e:
            raise ValidationError(f"invalid field kind: {f.get('kind')!r}") from e
        defs = {d.name.casefold(): d for d in ops.node_fields(tx, nid)}
        d = None if f.get("adhoc") else defs.get(f["name"].casefold())
        if d is None or (src_kind is F.Kind.NODE_LINK) != (d.kind is F.Kind.NODE_LINK):
            taken = set(defs)
            name = f["name"] if f["name"].casefold() not in taken else ops._unique_adhoc_name(f["name"], taken)
            opts = {k: f[k] for k in F.OPTION_KEYS if k in f} if f.get("adhoc") else {}
            d = ops._get_def(tx, ops._add_field_def(tx, "node", nid, name, src_kind,
                                                    ops.DEFAULT_CURRENCY, opts))
        if src_kind is F.Kind.NODE_LINK:
            links.append((nid, d, f["value"]))
            return
        value = F.parse(src_kind, f["value"])
        conv = ops._try_convert(value, src_kind, d, ops.DEFAULT_CURRENCY)
        if conv is None:
            d = ops._get_def(tx, ops._add_field_def(
                tx, "node", nid, ops._unique_adhoc_name(f["name"], set(defs)), src_kind,
                ops.DEFAULT_CURRENCY, {}))
            conv = value
        ops._write_value(tx, nid, d, conv)

    def make(n: dict, parent: int | None) -> int:
        try:
            tid: int | None = T.find_type(tx, n.get("type") or "Node").id
        except NotFoundError:
            tid = None
        nid = ops._create_node(tx, n["name"], parent, None, tid, n.get("notes", ""))
        upd = {k: n[k] for k in ("created_at", "modified_at") if n.get(k)}
        if n.get("expanded"):
            upd["expanded"] = 1
        if upd:
            tx.update("node", nid, upd)
        add_manual(tx, nid, n.get("tags", []))
        for f in n.get("fields", []):
            put_value(nid, f)
        if "ref" in n:
            ref_map[n["ref"]] = nid
        for c in n.get("children", []):
            make(c, nid)
        ops._recompute_parsed_tags(tx, nid)
        return nid

    for n in doc.get("nodes", []):
        new_ids.append(make(n, parent_id))
    for nid, d, ref in links:
        try:
            target = ref_map.get(int(ref))
        except (TypeError, ValueError):
            target = None
        if target is not None:
            ops._write_value(tx, nid, d, target)

    # ---- bookmarks & saved searches -------------------------------------------
    for b in doc.get("bookmarks", []):
        target = ref_map.get(b.get("node"))
        if target is None:
            continue
        letter = b.get("letter")
        if letter and tx.read_one("SELECT 1 FROM bookmark WHERE letter = ?", (letter,)):
            letter = None
        ops.set_bookmark(store, target, letter=letter, name=b.get("name"))
    for s in doc.get("saved_searches", []):
        if not tx.read_one("SELECT 1 FROM saved_search WHERE name = ?", (s["name"],)):
            sid = ops.save_search(store, s["name"], s["query"])
            if s.get("pinned"):
                ops.set_search_pinned(store, sid, True)
    return new_ids
