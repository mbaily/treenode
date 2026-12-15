"""CSV: one row per node. Columns: id, parent_id, path, name, type, tags,
notes, then one column per field name. Import rebuilds the hierarchy from
id/parent_id when present, otherwise from `path` (components separated by
'/', with '\\/' and '\\\\' escapes)."""

import csv
import io
from collections.abc import Iterator

from treenode.core import fields as F
from treenode.core import ops
from treenode.core.query import resolve_node_ref
from treenode.core.store import Store, Tx
from treenode.errors import ValidationError
from treenode.io.common import Snapshot, add_manual, export_roots, resolve_type, walk_with_depth

BASE = ["id", "parent_id", "path", "name", "type", "tags", "notes"]


def escape(name: str) -> str:
    return name.replace("\\", "\\\\").replace("/", "\\/")


def split_path(path: str) -> list[str]:
    parts, cur, esc = [], [], False
    for ch in path:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == "/":
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def export(store: Store, roots: list[int] | None = None) -> str:
    idx = store.index
    rows = []
    field_cols: dict[str, str] = {}  # casefold -> display name, first-seen order
    snap = Snapshot(store)
    paths: dict[int, str] = {}
    for nid, _ in walk_with_depth(store, export_roots(store, roots)):
        node = snap.nodes[nid]
        own = escape(node["name"])
        par = node["parent_id"]
        if par is not None and par not in paths:  # subtree export: escaped ancestor path
            paths[par] = "/".join(escape(idx.get(i).name)
                                  for i in [*reversed(idx.ancestors(par)), par])
        paths[nid] = own if par is None else f"{paths[par]}/{own}"
        row = {"id": nid, "parent_id": par or "", "path": paths[nid], "name": node["name"],
               "type": snap.type_name(node["type_id"]),
               "tags": " ".join("#" + t for t in snap.tags.get(nid, [])), "notes": node["notes"]}
        for d, value in snap.field_values(nid):
            field_cols.setdefault(d.name.casefold(), d.name)
            row["f:" + d.name.casefold()] = F.canonical_text(d.kind, value)
        rows.append(row)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(BASE + list(field_cols.values()))
    for r in rows:
        w.writerow([r[c] for c in BASE] + [r.get("f:" + k, "") for k in field_cols])
    return buf.getvalue()


def _rows(reader: csv.DictReader) -> Iterator[tuple[int, dict]]:
    """(line number, row); malformed CSV (e.g. a stray quote or bare CR) is a
    ValidationError, not a crash."""
    try:
        for r in reader:
            yield reader.line_num, r
    except csv.Error as e:
        raise ValidationError(f"CSV line {reader.line_num}: {e}") from None


def import_(
    tx: Tx,
    text: str,
    parent_id: int | None,
    *,
    default_currency: str = ops.DEFAULT_CURRENCY,
) -> list[int]:
    # CRLF/CR -> LF first, also inside quoted notes (like the web client's
    # parseCsvRows in frontend/src/lib/domain/io_formats.ts, which must read
    # every input the same way: the server re-parses the client's import text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    csv.field_size_limit(max(csv.field_size_limit(), 1 << 30))  # long notes
    reader = csv.DictReader(io.StringIO(text, newline=""))
    try:
        cols = reader.fieldnames or []
    except csv.Error as e:
        raise ValidationError(f"CSV header: {e}") from None
    if not cols:
        return []  # empty file
    if "name" not in cols and "path" not in cols:
        raise ValidationError("CSV needs a 'name' or 'path' column")
    field_cols = [c for c in cols if c not in BASE]
    use_ids = "id" in cols and "parent_id" in cols
    by_old_id: dict[str, int] = {}
    by_path: dict[tuple[str, ...], int] = {}
    types: dict[str, int] = {}
    roots: list[int] = []

    def ensure_path(parts: tuple[str, ...]) -> int | None:
        if not parts:
            return parent_id
        if parts not in by_path:
            par = ensure_path(parts[:-1])
            by_path[parts] = ops._create_node(tx, parts[-1], par, None, None)
            if par == parent_id:
                roots.append(by_path[parts])
        return by_path[parts]

    for lineno, r in _rows(reader):
        parts = tuple(split_path(r["path"])) if r.get("path") else ()
        name = (r.get("name") or (parts[-1] if parts else "")).strip()
        if not name:
            raise ValidationError(f"CSV line {lineno}: empty name")
        if use_ids and r.get("id"):
            par = by_old_id.get(r["parent_id"] or "", parent_id)
        else:
            par = ensure_path(parts[:-1])
        nid = ops._create_node(tx, name, par, None, resolve_type(tx, r.get("type"), types),
                               r.get("notes") or "")
        if par == parent_id:
            roots.append(nid)
        if r.get("id"):
            by_old_id[r["id"]] = nid
        if parts:
            by_path[parts] = nid
        add_manual(tx, nid, (r.get("tags") or "").split())
        defs = {d.name.casefold(): d for d in ops.node_fields(tx, nid)}
        for c in field_cols:
            raw = r.get(c) or ""
            if raw == "":
                continue
            d = defs.get(c.casefold())
            if d is None:
                kind = F.Kind.TEXT if "\n" in raw else F.Kind.STRING
                did = ops._add_field_def(tx, "node", nid, c, kind, default_currency, {})
                d = defs[c.casefold()] = ops._get_def(tx, did)  # a repeated column reuses it
            try:
                if d.kind is F.Kind.NODE_LINK:
                    try:
                        value = F.parse(d.kind, raw)
                    except ValidationError:
                        hits = resolve_node_ref(tx.store, raw)
                        if len(hits) != 1:
                            raise ValidationError(
                                f"ambiguous node link {raw!r}" if hits else f"no node matching {raw!r}"
                            ) from None
                        value = hits[0]
                else:
                    value = F.parse(d.kind, raw, default_currency=default_currency)
                F.validate(d, value)
                if d.kind is F.Kind.NODE_LINK and value not in tx.index:
                    raise ValidationError(f"no node #{value}")
            except ValidationError as e:
                raise ValidationError(f"CSV line {lineno}, column {c!r}: {e}") from e
            ops._write_value(tx, nid, d, value)
        ops._recompute_parsed_tags(tx, nid)
    return roots
