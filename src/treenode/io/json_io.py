"""Full-fidelity & lightweight JSON import/export.

Export produces the treenode JSON envelope:
  - Whole-DB (`roots=None`): all custom types, nodes, bookmarks, saved searches.
  - Subtree (`roots` given): only types needed by the exported subtree (plus
    their ancestor and child_type closure), nodes, and bookmarks within the
    subtree (DB-global saved_searches omitted).

Import accepts:
  - Treenode JSON envelope (`{"format": "treenode", "version": 1, ...}`)
  - A single bare node object (`{"name": ..., ...}`)
  - A JSON array of bare node objects (`[{"name": ..., ...}, ...]`)

Fields on import accept both the full typed list (`[{"name", "kind", "value"}]`)
and a shorthand mapping (`{"photo_id": "IMG_1", "count": 2, "price": {"kind": "currency", "value": "12 AUD"}}`).

Optional `merge=True` (and optional `merge_key="field_name"`) performs a
non-destructive upsert: existing nodes matched by `merge_key` (anywhere in the
target scope) or by sibling name (case-insensitive) are updated in place without
deleting unmentioned fields, manual tags, or children.
"""

from __future__ import annotations

import json
import re
from typing import Any

from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.store import Store, Tx
from treenode.errors import NotFoundError, TreenodeError, ValidationError
from treenode.io.common import Snapshot, add_manual, export_roots

FORMAT = "treenode"
VERSION = 1

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_URL_RE = re.compile(r"^https?://\S+$", re.I)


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


def _needed_type_ids(store: Store, snap: Snapshot, exported: set[int]) -> set[int]:
    """Closure of type IDs used by `exported` nodes (ancestors + child_type refs)."""
    all_by_id = {t.id: t for t in T.all_types(store)}
    needed: set[int] = set()
    stack = [snap.nodes[nid]["type_id"] for nid in exported]
    while stack:
        tid = stack.pop()
        if tid in needed or tid not in all_by_id:
            continue
        needed.add(tid)
        t = all_by_id[tid]
        if t.parent_id is not None:
            stack.append(t.parent_id)
        if t.child_type_id is not None:
            stack.append(t.child_type_id)
    return needed


def export_node_dicts(store: Store, roots: list[int] | None = None) -> tuple[list[dict], set[int], Snapshot]:
    """Return `(root_node_dicts, all_exported_node_ids, snap)`."""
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

    exported: set[int] = set()
    for r in root_ids:
        exported.update(store.index.walk(r, include_root=True))
    return [node(r) for r in root_ids], exported, snap


def export(store: Store, roots: list[int] | None = None) -> str:
    nodes_out, exported, snap = export_node_dicts(store, roots)
    is_subtree = roots is not None
    needed = _needed_type_ids(store, snap, exported) if is_subtree else None

    types = []
    stack = list(reversed(T.child_types(store, None)))
    while stack:  # pre-order so parents precede children
        t = stack.pop()
        stack.extend(reversed(T.child_types(store, t.id)))
        if t.builtin:
            continue
        if needed is not None and t.id not in needed:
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

    doc: dict[str, Any] = {
        "format": FORMAT, "version": VERSION, "types": types,
        "nodes": nodes_out,
        "bookmarks": [{"letter": b["letter"], "name": b["name"], "node": b["node_id"]}
                      for b in store.read("SELECT * FROM bookmark ORDER BY position")
                      if b["node_id"] in exported],
    }
    if not is_subtree:
        doc["saved_searches"] = [
            {"name": s["name"], "query": s["query"],
             **({"pinned": True} if s.get("pinned") else {})}
            for s in store.read("SELECT * FROM saved_search ORDER BY position")
        ]
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def _normalize_doc(raw: Any) -> dict[str, Any]:
    """Normalize a parsed JSON value (envelope, bare node, or array of nodes)
    into a standard envelope dict."""
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict) or "name" not in item:
                raise ValidationError("JSON array items must be node objects with a 'name' field")
        return {"format": FORMAT, "version": VERSION, "nodes": raw}
    if isinstance(raw, dict):
        if "format" in raw:
            if raw.get("format") != FORMAT:
                raise ValidationError("not a treenode JSON export")
            if raw.get("version", 0) > VERSION:
                raise ValidationError("JSON export is from a newer version")
            return raw
        if "name" in raw:
            return {"format": FORMAT, "version": VERSION, "nodes": [raw]}
    raise ValidationError("not a treenode JSON export (expected 'format': 'treenode' or a node with 'name')")


def import_(
    tx: Tx,
    text: str,
    parent_id: int | None,
    *,
    position: int | None = None,
    merge: bool = False,
    merge_key: str | None = None,
    stats: dict[str, int] | None = None,
) -> list[int]:
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValidationError(f"invalid JSON: {e}") from e
    doc = _normalize_doc(raw)
    try:
        return import_doc(
            tx, doc, parent_id,
            position=position, merge=merge, merge_key=merge_key, stats=stats,
        )
    except TreenodeError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError, IndexError) as e:
        raise ValidationError(f"malformed treenode JSON export ({type(e).__name__}: {e})") from None


def _scalar_to_text(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return val
    return json.dumps(val, ensure_ascii=False)


def _infer_kind_and_text(val: Any) -> tuple[F.Kind, str]:
    if isinstance(val, bool):
        return F.Kind.BOOLEAN, ("true" if val else "false")
    if isinstance(val, int):
        return F.Kind.INTEGER, str(val)
    if isinstance(val, float):
        return F.Kind.FLOAT, str(val)
    if isinstance(val, str):
        if "\n" in val:
            return F.Kind.TEXT, val
        if _ISO_DATE_RE.match(val):
            try:
                F.parse(F.Kind.DATE, val)
                return F.Kind.DATE, val
            except ValidationError:
                pass
        if _URL_RE.match(val):
            return F.Kind.URL, val
        return F.Kind.STRING, val
    return F.Kind.STRING, json.dumps(val, ensure_ascii=False)


def _iter_field_entries(raw_fields: Any) -> list[dict[str, Any]]:
    """Normalize `node['fields']` (list of dicts OR shorthand dict) to a list of entries."""
    if not raw_fields:
        return []
    if isinstance(raw_fields, list):
        out: list[dict[str, Any]] = []
        for f in raw_fields:
            if not isinstance(f, dict) or "name" not in f:
                raise ValidationError("field list entries must be objects with 'name'")
            out.append(f)
        return out
    if isinstance(raw_fields, dict):
        out = []
        for fname, fval in raw_fields.items():
            if fval is None:
                continue
            if isinstance(fval, dict) and "value" in fval:
                if fval["value"] is None:
                    continue
                entry = dict(fval)
                entry["name"] = str(fname)
                out.append(entry)
            else:
                out.append({"name": str(fname), "value": fval})
        return out
    raise ValidationError("'fields' must be a list or an object")


def _extract_merge_key_val(node_dict: dict[str, Any], merge_key_fold: str) -> str | None:
    for entry in _iter_field_entries(node_dict.get("fields")):
        if str(entry["name"]).casefold() == merge_key_fold:
            v = entry.get("value")
            if v is not None:
                s = _scalar_to_text(v).strip()
                if s:
                    return s
    return None


def _build_merge_key_index(tx: Tx, scope_parent: int | None, merge_key: str) -> dict[str, int]:
    """Map field value_text -> live node_id for all live nodes in `scope_parent` subtree."""
    live = set(tx.index.walk(scope_parent))
    if not live:
        return {}
    rows = tx.read(
        "SELECT fv.node_id, fv.value_text FROM field_value fv "
        "JOIN field_def fd ON fd.id = fv.field_def_id "
        "WHERE LOWER(fd.name) = ?",
        (merge_key.casefold(),),
    )
    out: dict[str, int] = {}
    for r in rows:
        nid = r["node_id"]
        if nid in live:
            val = (r["value_text"] or "").strip()
            if val and val not in out:
                out[val] = nid
    return out


def import_doc(
    tx: Tx,
    doc: dict[str, Any],
    parent_id: int | None,
    *,
    position: int | None = None,
    merge: bool = False,
    merge_key: str | None = None,
    stats: dict[str, int] | None = None,
) -> list[int]:
    store = tx.store
    if merge_key is not None:
        merge_key = merge_key.strip() or None
    if merge_key:
        merge = True
    if stats is not None:
        stats.setdefault("created", 0)
        stats.setdefault("updated", 0)

    # ---- types --------------------------------------------------------------
    created_types: list[dict] = []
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
        created_types.append(t | {"id": tid})
    for t in created_types:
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
    links: list[tuple[int, F.FieldDef, Any]] = []
    root_ids: list[int] = []
    key_index: dict[str, int] = (
        _build_merge_key_index(tx, parent_id, merge_key) if merge_key else {}
    )
    merge_key_fold = merge_key.casefold() if merge_key else ""

    def put_value(nid: int, f: dict[str, Any]) -> None:
        defs = {d.name.casefold(): d for d in ops.node_fields(tx, nid)}
        fname = str(f["name"])
        raw_val = f.get("value")
        if raw_val is None:
            return
        existing_def = None if f.get("adhoc") else defs.get(fname.casefold())
        if "kind" in f and f["kind"] is not None:
            try:
                src_kind = F.Kind(f["kind"])
            except ValueError as e:
                raise ValidationError(f"invalid field kind: {f.get('kind')!r}") from e
            raw_text = _scalar_to_text(raw_val)
        elif existing_def is not None:
            src_kind = existing_def.kind
            raw_text = _scalar_to_text(raw_val)
        else:
            src_kind, raw_text = _infer_kind_and_text(raw_val)

        d = existing_def
        if d is None or (src_kind is F.Kind.NODE_LINK) != (d.kind is F.Kind.NODE_LINK):
            # In merge mode, reuse an existing ad-hoc field with the same name & compatible kind
            reuse = defs.get(fname.casefold())
            if reuse is not None and (src_kind is F.Kind.NODE_LINK) == (reuse.kind is F.Kind.NODE_LINK):
                d = reuse
            else:
                taken = set(defs)
                new_name = fname if fname.casefold() not in taken else ops._unique_adhoc_name(fname, taken)
                opts = {k: f[k] for k in F.OPTION_KEYS if k in f} if f.get("adhoc") else {}
                d = ops._get_def(tx, ops._add_field_def(tx, "node", nid, new_name, src_kind,
                                                        ops.DEFAULT_CURRENCY, opts))
        if src_kind is F.Kind.NODE_LINK:
            links.append((nid, d, raw_text))
            return
        value = F.parse(src_kind, raw_text)
        conv = ops._try_convert(value, src_kind, d, ops.DEFAULT_CURRENCY)
        if conv is None:
            d = ops._get_def(tx, ops._add_field_def(
                tx, "node", nid, ops._unique_adhoc_name(fname, set(defs)), src_kind,
                ops.DEFAULT_CURRENCY, {}))
            conv = value
        ops._write_value(tx, nid, d, conv)

    def resolve_explicit_type(type_name: Any) -> int | None:
        if not type_name or not str(type_name).strip():
            return None
        try:
            return T.find_type(tx, str(type_name)).id
        except NotFoundError:
            return None

    def find_match(n: dict[str, Any], parent: int | None) -> int | None:
        if not merge:
            return None
        if merge_key_fold:
            kv = _extract_merge_key_val(n, merge_key_fold)
            if kv is not None and kv in key_index:
                cand = key_index[kv]
                if tx.index.is_live(cand):
                    return cand
        want = str(n["name"]).casefold()
        for cid in tx.index.children(parent):
            if tx.index.get(cid).name.casefold() == want:
                return cid
        return None

    def make(n: dict[str, Any], parent: int | None, pos: int | None = None) -> tuple[int, bool]:
        """Create or merge one node and its children. Returns `(node_id, was_created)`."""
        if not isinstance(n, dict) or "name" not in n:
            raise ValidationError("each node must be an object with a 'name' field")
        existing = find_match(n, parent)
        if existing is not None:
            nid = existing
            cur = tx.get("node", nid)
            assert cur is not None
            upd: dict[str, Any] = {}
            new_name = str(n["name"])
            if new_name != cur["name"]:
                ops._check_name(new_name)
                upd["name"] = new_name
            if "notes" in n and n["notes"] is not None and str(n["notes"]) != cur["notes"]:
                upd["notes"] = str(n["notes"])
            if "expanded" in n and n["expanded"] and not cur["expanded"]:
                upd["expanded"] = 1
            if upd:
                upd["modified_at"] = tx.now
                tx.update("node", nid, upd)
            if n.get("type"):
                tid = resolve_explicit_type(n["type"])
                if tid is not None and tid != cur["type_id"]:
                    ops.change_node_type(store, [nid], tid)
            if "tags" in n and n["tags"]:
                add_manual(tx, nid, list(n["tags"]))
            if "fields" in n:
                for f in _iter_field_entries(n["fields"]):
                    put_value(nid, f)
            ops._recompute_parsed_tags(tx, nid)
            if "ref" in n:
                ref_map[n["ref"]] = nid
            if stats is not None:
                stats["updated"] += 1
            for c in n.get("children", []):
                make(c, nid, None)
            return nid, False

        tid = resolve_explicit_type(n.get("type"))
        nid = ops._create_node(tx, str(n["name"]), parent, pos, tid, str(n.get("notes", "") or ""))
        upd = {k: n[k] for k in ("created_at", "modified_at") if n.get(k)}
        if n.get("expanded"):
            upd["expanded"] = 1
        if upd:
            tx.update("node", nid, upd)
        add_manual(tx, nid, list(n.get("tags", []) or []))
        for f in _iter_field_entries(n.get("fields")):
            put_value(nid, f)
        if "ref" in n:
            ref_map[n["ref"]] = nid
        if merge_key_fold:
            kv = _extract_merge_key_val(n, merge_key_fold)
            if kv is not None:
                key_index[kv] = nid
        if stats is not None:
            stats["created"] += 1
        for c in n.get("children", []):
            make(c, nid, None)
        ops._recompute_parsed_tags(tx, nid)
        return nid, True

    cur_pos = position
    for n in doc.get("nodes", []):
        nid, was_created = make(n, parent_id, cur_pos)
        root_ids.append(nid)
        if was_created and cur_pos is not None:
            cur_pos += 1

    for nid, d, ref in links:
        target = ref_map.get(ref)
        if target is None:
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
    return root_ids
