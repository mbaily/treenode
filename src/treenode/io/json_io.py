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
import math
import re
from typing import Any

from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.store import Store, Tx
from treenode.errors import NotFoundError, TreenodeError, ValidationError
from treenode.io.common import Snapshot, add_manual, export_roots, resolve_type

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


def _override_opts(
    d: F.FieldDef,
    base: F.FieldDef | None,
    parent_eff: F.FieldDef | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in F.OPTION_KEYS:
        v = getattr(d, k)
        diff_base = base is not None and v != getattr(base, k)
        diff_parent = parent_eff is not None and v != getattr(parent_eff, k)
        if k in ("required", "allow_cancelled"):
            if v or diff_base or diff_parent:
                out[k] = bool(v)
        elif v is not None or diff_base or diff_parent:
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
    with store.read_snapshot(sync=True):
        root_ids = export_roots(store, roots)
        snap = Snapshot(store)

        def make_dict(nid: int) -> dict:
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
                **({"favourite": True} if row.get("favourite") else {}),
                "expanded": bool(row["expanded"]), "created_at": row["created_at"],
                "modified_at": row["modified_at"], "fields": fl,
                "children": [],
            }

        exported: set[int] = set()
        nodes_out: list[dict] = []
        stack: list[tuple[int, list[dict]]] = [(r, nodes_out) for r in reversed(root_ids)]
        while stack:
            nid, target = stack.pop()
            exported.add(nid)
            obj = make_dict(nid)
            target.append(obj)
            kids = store.index.children(nid)
            if kids:
                child_list = obj["children"]
                stack.extend((c, child_list) for c in reversed(kids))
        return nodes_out, exported, snap


def export(store: Store, roots: list[int] | None = None) -> str:
    with store.read_snapshot(sync=True):
        return _export_in_snapshot(store, roots)


def _export_in_snapshot(store: Store, roots: list[int] | None = None) -> str:
    nodes_out, exported, snap = export_node_dicts(store, roots)
    is_subtree = roots is not None
    needed = _needed_type_ids(store, snap, exported) if is_subtree else None

    all_type_defs = {
        r["id"]: F.FieldDef.from_row(r)
        for r in store.read("SELECT * FROM field_def WHERE owner_kind = 'type'")
    }
    parent_eff_cache: dict[int, dict[int, F.FieldDef]] = {}

    def _parent_eff(parent_id: int | None) -> dict[int, F.FieldDef]:
        if parent_id is None:
            return {}
        if parent_id not in parent_eff_cache:
            parent_eff_cache[parent_id] = {
                d.id: d for d in T.effective_type_fields(store, parent_id)
            }
        return parent_eff_cache[parent_id]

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
        peff = _parent_eff(t.parent_id) if any(d.overrides_def_id for d in own) else {}
        types.append({
            "name": t.name,
            "parent": T.get_type(store, t.parent_id).name if t.parent_id else None,
            "icon": t.icon, "color": t.color,
            "child_type": T.get_type(store, t.child_type_id).name if t.child_type_id else None,
            "default_tags": T.own_default_tags(store, t.id),
            "fields": [{"name": d.name, "kind": d.kind.value, **_opts(d)}
                       for d in own if d.overrides_def_id is None],
            "overrides": sorted(
                (
                    {"field": d.name, **ov}
                    for d in own if d.overrides_def_id
                    if (ov := _override_opts(d, all_type_defs.get(d.overrides_def_id), peff.get(d.overrides_def_id)))
                ),
                key=lambda o: o["field"],
            ),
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
             **({"pinned": True} if s.get("pinned") else {}),
             **({"view_mode": s["view_mode"]} if s.get("view_mode") == "tree" else {})}
            for s in store.read("SELECT * FROM saved_search ORDER BY position")
        ]
        voice_rows = store.read("SELECT * FROM voice_readout ORDER BY position")
        if voice_rows:
            doc["voice_readouts"] = [
                {
                    "name": v["name"],
                    "query": v["query"],
                    "max_words": v["max_words"],
                    **({"skip_tags": True} if v.get("skip_tags") else {}),
                    **({"pinned": True} if v.get("pinned") else {}),
                }
                for v in voice_rows
            ]
        from treenode.core.planner import (
            config_to_dict,
            load_planner_profiles,
            normalize_config,
            normalize_context_tags,
            planner_state_key,
            sanitize_cost,
        )

        profiles = load_planner_profiles(store)
        single_default = len(profiles) == 1 and profiles[0].id == 1 and profiles[0].name.casefold() == "default"
        if single_default:
            ctx_rows = store.read("SELECT * FROM planner_context WHERE profile_id = 1 ORDER BY position, id")
            if ctx_rows:
                doc["planner_contexts"] = [
                    {
                        "name": c["name"],
                        "tags": normalize_context_tags(json.loads(c["tags"] or "[]")),
                        **({"cost": sanitize_cost(c["cost"])} if sanitize_cost(c["cost"]) != 1.0 else {}),
                        **({"pinned": True} if c.get("pinned") else {}),
                    }
                    for c in ctx_rows
                ]
            cfg_row = store.get("planner_state", planner_state_key("config", 1)) or store.get("planner_state", "config")
            if cfg_row is not None:
                try:
                    parsed_cfg = json.loads(cfg_row["value_json"])
                except (TypeError, ValueError):
                    parsed_cfg = None
                if isinstance(parsed_cfg, dict):
                    doc["planner_config"] = config_to_dict(normalize_config(parsed_cfg))
        else:
            exp_profiles = []
            for prof in profiles:
                ctx_rows = store.read(
                    "SELECT * FROM planner_context WHERE profile_id = ? ORDER BY position, id",
                    (prof.id,),
                )
                entry: dict[str, Any] = {
                    "name": prof.name,
                    "contexts": [
                        {
                            "name": c["name"],
                            "tags": normalize_context_tags(json.loads(c["tags"] or "[]")),
                            **({"cost": sanitize_cost(c["cost"])} if sanitize_cost(c["cost"]) != 1.0 else {}),
                            **({"pinned": True} if c.get("pinned") else {}),
                        }
                        for c in ctx_rows
                    ],
                }
                cfg_row = store.get("planner_state", planner_state_key("config", prof.id))
                if cfg_row is None and prof.id == 1:
                    cfg_row = store.get("planner_state", "config")
                if cfg_row is not None:
                    try:
                        parsed_cfg = json.loads(cfg_row["value_json"])
                    except (TypeError, ValueError):
                        parsed_cfg = None
                    if isinstance(parsed_cfg, dict):
                        entry["config"] = config_to_dict(normalize_config(parsed_cfg))
                exp_profiles.append(entry)
            doc["planner_profiles"] = exp_profiles
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def _check_opts(raw: dict[str, Any]) -> dict[str, Any]:
    opts: dict[str, Any] = {}
    for k in F.OPTION_KEYS:
        if k not in raw:
            continue
        v = raw[k]
        if k in ("required", "allow_cancelled"):
            if not isinstance(v, bool):
                raise ValidationError(f"field option '{k}' must be a boolean")
            opts[k] = v
        elif k == "enum_values":
            if v is not None and (not isinstance(v, list) or not all(isinstance(x, str) for x in v)):
                raise ValidationError("field option 'enum_values' must be a list of strings or null")
            opts[k] = v
        else:
            if v is not None and not isinstance(v, str):
                raise ValidationError(f"field option '{k}' must be a string or null")
            opts[k] = v
    return opts


def _check_opt_str(val: Any, label: str) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValidationError(f"{label} must be a string")
    return val


def _check_str_list(val: Any, label: str) -> list[str]:
    if val is None:
        return []
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ValidationError(f"{label} must be a list of strings")
    return list(val)


def _check_opt_list(val: Any, label: str) -> list[Any]:
    if val is None:
        return []
    if not isinstance(val, list):
        raise ValidationError(f"{label} must be a list")
    return val


def _normalize_doc(raw: Any) -> dict[str, Any]:
    """Normalize a parsed JSON value (envelope, bare node, or array of nodes)
    into a standard envelope dict."""
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise ValidationError("JSON array items must be node objects with a string 'name' field")
        return {"format": FORMAT, "version": VERSION, "nodes": raw}
    if isinstance(raw, dict):
        if "format" in raw:
            if raw.get("format") != FORMAT:
                raise ValidationError("not a treenode JSON export")
            ver = raw.get("version", 0)
            if isinstance(ver, bool) or not isinstance(ver, int) or ver < 0:
                raise ValidationError("invalid JSON export version")
            if ver > VERSION:
                raise ValidationError("JSON export is from a newer version")
            for key in ("types", "nodes", "bookmarks", "saved_searches", "voice_readouts", "planner_contexts", "planner_profiles"):
                if key in raw and raw[key] is not None and not isinstance(raw[key], list):
                    raise ValidationError(f"JSON export '{key}' must be a list")
            if "planner_config" in raw and raw["planner_config"] is not None and not isinstance(raw["planner_config"], dict):
                raise ValidationError("JSON export 'planner_config' must be an object")
            return raw
        if "name" in raw:
            if not isinstance(raw.get("name"), str):
                raise ValidationError("node 'name' must be a string")
            return {"format": FORMAT, "version": VERSION, "nodes": [raw]}
    raise ValidationError("not a treenode JSON export (expected 'format': 'treenode' or a node with 'name')")


def _reject_constant(val: str) -> Any:
    raise ValidationError(f"non-standard JSON constant not allowed: {val}")


def _validate_parsed_json(obj: Any) -> None:
    """Reject lone UTF-16 surrogates and non-finite floats (e.g. 1e1000) iteratively."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            try:
                cur.encode("utf-8")
            except UnicodeEncodeError as e:
                raise ValidationError("JSON contains invalid lone UTF-16 surrogate") from e
        elif isinstance(cur, float):
            if not math.isfinite(cur):
                raise ValidationError("non-finite JSON number not allowed")
        elif isinstance(cur, dict):
            for k, v in cur.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)


def loads_strict(text: str) -> Any:
    """Parse strict RFC 8259 JSON (rejects NaN/Infinity, >4300-digit ints,
    overflow floats, and lone UTF-16 surrogates) raising ValidationError."""
    try:
        raw = json.loads(text, parse_constant=_reject_constant)
    except ValidationError:
        raise
    except (json.JSONDecodeError, ValueError) as e:
        raise ValidationError(f"invalid JSON: {e}") from e
    _validate_parsed_json(raw)
    return raw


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
    raw = loads_strict(text)
    is_envelope = isinstance(raw, dict) and "format" in raw
    doc = _normalize_doc(raw)
    try:
        return import_doc(
            tx, doc, parent_id,
            position=position, merge=merge, merge_key=merge_key, stats=stats,
            explicit_fields=is_envelope,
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
    if raw_fields is None or raw_fields == [] or raw_fields == {}:
        return []
    if isinstance(raw_fields, list):
        out: list[dict[str, Any]] = []
        for f in raw_fields:
            if not isinstance(f, dict) or not isinstance(f.get("name"), str) or not f["name"].strip():
                raise ValidationError("field list entries must be objects with a non-empty string 'name'")
            out.append(f)
        return out
    if isinstance(raw_fields, dict):
        out = []
        for fname, fval in raw_fields.items():
            if not isinstance(fname, str) or not fname.strip():
                raise ValidationError("field name cannot be empty")
            if fval is None:
                continue
            if isinstance(fval, dict) and "value" in fval:
                if fval["value"] is None:
                    continue
                entry = dict(fval)
                entry["name"] = fname
                out.append(entry)
            else:
                out.append({"name": fname, "value": fval})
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
    want_key = merge_key.casefold()
    rows = tx.read(
        "SELECT fv.node_id, fd.name, fv.value_text FROM field_value fv "
        "JOIN field_def fd ON fd.id = fv.field_def_id"
    )
    out: dict[str, int] = {}
    for r in rows:
        nid = r["node_id"]
        if nid in live and r["name"].casefold() == want_key:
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
    explicit_fields: bool = False,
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
    for t in _check_opt_list(doc.get("types"), "'types'"):
        if not isinstance(t, dict) or not isinstance(t.get("name"), str):
            raise ValidationError("type entries must be objects with a string 'name'")
        try:
            T.find_type(tx, t["name"])
            continue
        except NotFoundError:
            pass
        parent_name = _check_opt_str(t.get("parent"), "type 'parent'")
        try:
            parent = T.find_type(tx, parent_name).id if parent_name else 1
        except NotFoundError:
            parent = 1
        icon = _check_opt_str(t.get("icon"), "type 'icon'")
        color = _check_opt_str(t.get("color"), "type 'color'")
        tid = ops.create_type(store, t["name"], parent, icon=icon, color=color)
        default_tags = _check_str_list(t.get("default_tags"), "type 'default_tags'")
        if default_tags:
            ops.set_type_default_tags(store, tid, default_tags)
        for f in _check_opt_list(t.get("fields"), "type 'fields'"):
            if not isinstance(f, dict) or not isinstance(f.get("name"), str) or not isinstance(f.get("kind"), str):
                raise ValidationError("type field entries must have string 'name' and 'kind'")
            opts = _check_opts(f)
            ops._add_field_def(tx, "type", tid, f["name"], f["kind"], ops.DEFAULT_CURRENCY, opts)
        created_types.append(t | {"id": tid})
    for t in created_types:
        child_type = _check_opt_str(t.get("child_type"), "type 'child_type'")
        if child_type:
            try:
                ops.set_type_child_type(store, t["id"], T.find_type(tx, child_type).id)
            except NotFoundError:
                pass
        eff = {d.name.casefold(): d for d in T.effective_type_fields(tx, t["id"])}
        for o in _check_opt_list(t.get("overrides"), "type 'overrides'"):
            if not isinstance(o, dict) or not isinstance(o.get("field"), str):
                raise ValidationError("type override entries must have string 'field'")
            base = eff.get(o["field"].casefold())
            if base is not None and base.owner_id != t["id"]:
                ops.set_field_override(store, t["id"], base.id, **_check_opts(o))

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
                opts = _check_opts(f) if f.get("adhoc") else {}
                d = ops._get_def(tx, ops._add_field_def(tx, "node", nid, new_name, src_kind,
                                                        ops.DEFAULT_CURRENCY, opts))
        if src_kind is F.Kind.NODE_LINK:
            links.append((nid, d, raw_text))
            return
        value = F.parse(src_kind, raw_text)
        if explicit_fields and src_kind is d.kind:
            conv = value
        else:
            conv = ops._try_convert(value, src_kind, d, ops.DEFAULT_CURRENCY)
            if conv is None:
                d = ops._get_def(tx, ops._add_field_def(
                    tx, "node", nid, ops._unique_adhoc_name(fname, set(defs)), src_kind,
                    ops.DEFAULT_CURRENCY, {}))
                conv = value
        ops._write_value(tx, nid, d, conv)

    type_cache: dict[str, int] = {}

    def resolve_explicit_type(type_name: Any) -> int | None:
        tname = _check_opt_str(type_name, "node 'type'")
        if not tname or not tname.strip():
            return None
        return resolve_type(tx, tname, type_cache)

    def record_ref(n: dict[str, Any], nid: int) -> None:
        if "ref" not in n or n["ref"] is None:
            return
        ref = n["ref"]
        if isinstance(ref, bool) or not isinstance(ref, (str, int)):
            raise ValidationError("node 'ref' must be a string or integer")
        ref_map[ref] = nid

    def find_match(n: dict[str, Any], parent: int | None) -> int | None:
        if not merge:
            return None
        if merge_key_fold:
            kv = _extract_merge_key_val(n, merge_key_fold)
            if kv is not None and kv in key_index:
                cand = key_index[kv]
                if tx.index.is_live(cand):
                    return cand
        want = n["name"].casefold()
        for cid in tx.index.children(parent):
            if tx.index.get(cid).name.casefold() == want:
                return cid
        return None

    def make(n: dict[str, Any], parent: int | None, pos: int | None = None) -> tuple[int, bool]:
        """Create or merge one node and its children. Returns `(node_id, was_created)`."""
        if not isinstance(n, dict) or not isinstance(n.get("name"), str):
            raise ValidationError("each node must be an object with a string 'name' field")
        name = n["name"]
        notes = _check_opt_str(n.get("notes"), "node 'notes'")
        tags = _check_str_list(n.get("tags"), "node 'tags'")
        children = _check_opt_list(n.get("children"), "node 'children'")
        type_name = _check_opt_str(n.get("type"), "node 'type'")

        existing = find_match(n, parent)
        if existing is not None:
            nid = existing
            cur = tx.get("node", nid)
            assert cur is not None
            upd: dict[str, Any] = {}
            if name != cur["name"]:
                ops._check_name(name)
                upd["name"] = name
            if "notes" in n and notes is not None and notes != cur["notes"]:
                upd["notes"] = notes
            if "favourite" in n and int(bool(n["favourite"])) != cur["favourite"]:
                upd["favourite"] = int(bool(n["favourite"]))
            if "expanded" in n and n["expanded"] and not cur["expanded"]:
                upd["expanded"] = 1
            if upd:
                upd["modified_at"] = tx.now
                tx.update("node", nid, upd)
            if type_name:
                tid = resolve_explicit_type(type_name)
                if tid is not None and tid != cur["type_id"]:
                    ops.change_node_type(store, [nid], tid)
            if tags:
                add_manual(tx, nid, tags)
            if "fields" in n:
                for f in _iter_field_entries(n["fields"]):
                    put_value(nid, f)
            ops._recompute_parsed_tags(tx, nid)
            record_ref(n, nid)
            if stats is not None:
                stats["updated"] += 1
            for c in children:
                make(c, nid, None)
            return nid, False

        tid = resolve_explicit_type(type_name)
        apply_defaults = not (explicit_fields and isinstance(n.get("fields"), list))
        nid = ops._create_node(tx, name, parent, pos, tid, notes or "", apply_defaults=apply_defaults)
        upd = {}
        for k in ("created_at", "modified_at"):
            ts = _check_opt_str(n.get(k), f"node '{k}'")
            if ts:
                upd[k] = ts
        if n.get("favourite"):
            upd["favourite"] = 1
        if n.get("expanded"):
            upd["expanded"] = 1
        if upd:
            tx.update("node", nid, upd)
        if tags:
            add_manual(tx, nid, tags)
        for f in _iter_field_entries(n.get("fields")):
            put_value(nid, f)
        record_ref(n, nid)
        if merge_key_fold:
            kv = _extract_merge_key_val(n, merge_key_fold)
            if kv is not None:
                key_index[kv] = nid
        if stats is not None:
            stats["created"] += 1
        for c in children:
            make(c, nid, None)
        ops._recompute_parsed_tags(tx, nid)
        return nid, True

    cur_pos = position
    for n in _check_opt_list(doc.get("nodes"), "'nodes'"):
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
    for b in _check_opt_list(doc.get("bookmarks"), "'bookmarks'"):
        if not isinstance(b, dict):
            raise ValidationError("bookmark entries must be objects")
        bnode = b.get("node")
        if isinstance(bnode, bool) or not isinstance(bnode, (str, int)):
            continue
        target = ref_map.get(bnode)
        if target is None:
            continue
        letter = _check_opt_str(b.get("letter"), "bookmark 'letter'")
        bname = _check_opt_str(b.get("name"), "bookmark 'name'")
        if letter and tx.read_one("SELECT 1 FROM bookmark WHERE letter = ?", (letter,)):
            letter = None
        ops.set_bookmark(store, target, letter=letter, name=bname)
    for s in _check_opt_list(doc.get("saved_searches"), "'saved_searches'"):
        if not isinstance(s, dict) or not isinstance(s.get("name"), str) or not isinstance(s.get("query"), str):
            raise ValidationError("saved_search entries must have string 'name' and 'query'")
        raw_vm = s.get("view_mode")
        if raw_vm is not None and (not isinstance(raw_vm, str) or raw_vm not in ops.VALID_SEARCH_VIEW_MODES):
            raise ValidationError("saved_search 'view_mode' must be 'list' or 'tree'")
        if not tx.read_one("SELECT 1 FROM saved_search WHERE name = ?", (s["name"],)):
            sid = ops.save_search(store, s["name"], s["query"], view_mode=raw_vm)
            if s.get("pinned"):
                ops.set_search_pinned(store, sid, True)
    for v in _check_opt_list(doc.get("voice_readouts"), "'voice_readouts'"):
        if not isinstance(v, dict) or not isinstance(v.get("name"), str) or not isinstance(v.get("query"), str):
            raise ValidationError("voice_readout entries must have string 'name' and 'query'")
        mw = v.get("max_words", 10)
        if isinstance(mw, bool) or not isinstance(mw, int) or mw < 0:
            raise ValidationError("voice_readout 'max_words' must be a non-negative integer")
        if not tx.read_one("SELECT 1 FROM voice_readout WHERE name = ? COLLATE NOCASE", (v["name"].strip(),)):
            vid = ops.save_voice_readout(store, v["name"], v["query"], mw, skip_tags=bool(v.get("skip_tags")))
            if v.get("pinned"):
                ops.set_voice_readout_pinned(store, vid, True)
    def _import_planner_contexts(raw_list: list[Any], target_pid: int) -> None:
        for pc in raw_list:
            if not isinstance(pc, dict) or not isinstance(pc.get("name"), str):
                raise ValidationError("planner_context entries must have a string 'name'")
            raw_tags = pc.get("tags", [])
            if not isinstance(raw_tags, list) or not all(isinstance(x, str) for x in raw_tags):
                raise ValidationError("planner_context 'tags' must be a list of strings")
            raw_cost = pc.get("cost", 1.0)
            if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)) or raw_cost <= 0:
                raise ValidationError("planner_context 'cost' must be a positive number")
            if not tx.read_one(
                "SELECT 1 FROM planner_context WHERE profile_id = ? AND name = ? COLLATE NOCASE",
                (target_pid, pc["name"].strip()),
            ):
                ops.save_planner_context(
                    store, pc["name"], raw_tags, float(raw_cost),
                    pinned=bool(pc.get("pinned")), profile_id=target_pid,
                )

    raw_profiles = _check_opt_list(doc.get("planner_profiles"), "'planner_profiles'")
    if raw_profiles:
        # If the DB is fresh (only empty Default profile), reuse id=1 for the first imported profile
        existing_profs = tx.read("SELECT * FROM planner_profile ORDER BY position, id")
        fresh_default = (
            len(existing_profs) == 1
            and existing_profs[0]["id"] == 1
            and existing_profs[0]["name"].casefold() == "default"
            and not tx.read("SELECT 1 FROM planner_context WHERE profile_id = 1")
            and tx.get("planner_state", "config:1") is None
        )
        for idx_p, pp in enumerate(raw_profiles):
            if not isinstance(pp, dict) or not isinstance(pp.get("name"), str):
                raise ValidationError("planner_profile entries must have a string 'name'")
            pname = pp["name"].strip()
            if not pname:
                raise ValidationError("profile name cannot be empty")
            existing = tx.read_one(
                "SELECT id FROM planner_profile WHERE name = ? COLLATE NOCASE", (pname,)
            )
            if existing is not None:
                tpid = existing["id"]
            elif idx_p == 0 and fresh_default:
                ops.rename_planner_profile(store, 1, pname)
                tpid = 1
            else:
                tpid = ops.create_planner_profile(store, pname)
            _import_planner_contexts(_check_opt_list(pp.get("contexts"), "'contexts'"), tpid)
            pcfg = pp.get("config")
            if pcfg is not None:
                if not isinstance(pcfg, dict):
                    raise ValidationError("planner_profile 'config' must be an object")
                ops.set_planner_config(store, pcfg, profile_id=tpid)
    else:
        _import_planner_contexts(_check_opt_list(doc.get("planner_contexts"), "'planner_contexts'"), 1)
        raw_pcfg = doc.get("planner_config")
        if raw_pcfg is not None:
            if not isinstance(raw_pcfg, dict):
                raise ValidationError("JSON export 'planner_config' must be an object")
            ops.set_planner_config(store, raw_pcfg, profile_id=1)
    return root_ids
