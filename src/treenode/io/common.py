"""Helpers shared by importers/exporters."""

import re
from collections.abc import Iterator

from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.fields import Kind
from treenode.core.store import Store, Tx
from treenode.core.tags import normalize_tag
from treenode.errors import NotFoundError


def export_roots(store: Store, roots: list[int] | None) -> list[int]:
    if roots is None:
        return list(store.index.roots())
    return store.index.topmost([r for r in roots if store.index.is_live(r)])


def walk_with_depth(store: Store, roots: list[int]) -> Iterator[tuple[int, int]]:
    """(node_id, depth) pre-order over the given roots and their live subtrees."""
    stack = [(r, 0) for r in reversed(roots)]
    while stack:
        nid, d = stack.pop()
        yield nid, d
        stack.extend((c, d + 1) for c in reversed(store.index.children(nid)))


def manual_tags(store: Store, node_id: int) -> list[str]:
    return [r["tag"] for r in store.read(
        "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual' ORDER BY tag",
        (node_id,))]


def type_name(store: Store, type_id: int) -> str:
    return T.get_type(store, type_id).name


def resolve_type(tx: Tx, name: str | None, cache: dict[str, int]) -> int | None:
    """Type id by name (case-insensitive); missing types are created under Node.
    No name: None, i.e. the parent's "new children are" type decides."""
    name = (name or "").strip()
    if not name:
        return None
    key = name.casefold()
    if key not in cache:
        try:
            cache[key] = T.find_type(tx, name).id
        except NotFoundError:
            cache[key] = ops.create_type(tx.store, name)
    return cache[key]


def add_manual(tx: Tx, node_id: int, tags: list[str]) -> None:
    for t in tags:
        try:
            tag = normalize_tag(t)
        except ValueError:
            continue
        pk = {"node_id": node_id, "tag": tag, "source": "manual"}
        if tx.get("node_tag", pk) is None:
            tx.insert("node_tag", pk)


BULLETS = ("- ", "* ", "+ ", "• ")


# A name that would read as a bulleted line once leading backslashes are
# removed; the text format writes it with one more backslash.
_ESCAPABLE_BULLET = re.compile(r"^(\\*)[-*+•](?: |$)")
# A name that would read as a checkbox prefix (`[ ] `, `[x] `, `[X] `, `[c] `, `[C] `)
# once leading backslashes are removed; txt/md export writes it with one more backslash.
_ESCAPABLE_CHECKBOX = re.compile(r"^(\\*)\[([ xXcC])\][ \t]+([^\n]+)$")


def escape_bullet(name: str) -> str:
    return "\\" + name if _ESCAPABLE_BULLET.match(name) else name


def escape_checkbox(name: str) -> str:
    return "\\" + name if _ESCAPABLE_CHECKBOX.match(name) else name


def strip_checkbox(text: str) -> tuple[str, bool | str | None]:
    """Parse a leading `[ ]`, `[x]`/`[X]`, or `[c]`/`[C]` checkbox marker.
    Returns `(name, state)` where state is False, True, 'cancelled', or None.
    A leading backslash unescapes a literal checkbox prefix."""
    m = _ESCAPABLE_CHECKBOX.match(text)
    if not m:
        return text, None
    if m.group(1):
        return text[1:], None
    name = m.group(3).strip()
    if not name:
        return text, None
    ch = m.group(2)
    if ch == " ":
        state: bool | str = False
    elif ch in ("x", "X"):
        state = True
    else:
        state = F.CANCELLED
    return name, state


def _pick_checkbox_name(taken: set[str]) -> str:
    for cand in ("completed", "done", "checked", "checkbox"):
        if cand not in taken:
            return cand
    i = 2
    while f"completed_{i}" in taken:
        i += 1
    return f"completed_{i}"


def apply_checkbox(tx: Tx, nid: int, state: bool | str) -> None:
    """Apply a parsed checkbox state (False, True, 'cancelled') to a newly
    created node: set the type's first checkbox field if present (enabling
    allow_cancelled if needed), otherwise add an ad-hoc 'completed' checkbox."""
    row = tx.get("node", nid)
    assert row is not None
    type_id = row["type_id"]
    cb_defs = [d for d in T.effective_type_fields(tx, type_id) if d.kind is Kind.CHECKBOX]
    if cb_defs:
        d = cb_defs[0]
        if state == F.CANCELLED and not d.allow_cancelled:
            eff_id = d.id
            for t in T.type_chain(tx, type_id):
                for od in T.own_field_defs(tx, "type", t.id):
                    if od.id == d.id or od.overrides_def_id == d.id:
                        eff_id = od.id
            tx.update("field_def", eff_id, {"allow_cancelled": 1})
    else:
        taken = {f.name.casefold() for f in ops.node_fields(tx, nid)}
        name = _pick_checkbox_name(taken)
        opts = {"allow_cancelled": True} if state == F.CANCELLED else {}
        did = ops._add_field_def(tx, "node", nid, name, Kind.CHECKBOX, ops.DEFAULT_CURRENCY, opts)
        d = ops._get_def(tx, did)
    if state is False:
        cur = tx.get("field_value", {"node_id": nid, "field_def_id": d.id})
        if cur is not None and cur["value_text"] != "false":
            ops._write_value(tx, nid, d, False)
    else:
        ops._write_value(tx, nid, d, state)


def strip_bullet(text: str) -> tuple[str, bool]:
    m = _ESCAPABLE_BULLET.match(text)
    if m and m.group(1):
        return text[1:], False
    for b in BULLETS:
        if text.startswith(b):
            return text[len(b):].strip(), True
    if text in ("-", "*", "+", "•"):
        return "", True
    return text, False


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip())


def parse_indented(lines: list[str]) -> list[tuple[int, str]]:
    """Indentation-stack parse of an outline (any consistent indent; tabs = 4
    spaces; leading bullets stripped). Returns (depth, text) in pre-order."""
    items: list[tuple[int, str]] = []
    stack: list[int] = []  # indent widths of open levels
    for raw in lines:
        line = raw.expandtabs(4).rstrip()
        text, _ = strip_bullet(raw.strip())  # the name as written (tabs inside it kept)
        if not text:
            continue
        indent = indent_of(line)
        while stack and stack[-1] >= indent:
            stack.pop()
        stack.append(indent)
        items.append((len(stack) - 1, text))
    return items


def build_from_items(tx: Tx, items: list[tuple],
                     parent_id: int | None, types: dict[str, int] | None = None) -> list[int]:
    """Create nodes from (depth, name, notes, manual_tags, type_name[, checkbox]) in
    pre-order. Depth jumps are clamped. Returns new root ids."""
    types = {} if types is None else types
    roots: list[int] = []
    stack: list[int] = []  # node id at each depth
    for item in items:
        depth, name, notes, tags, tname = item[:5]
        checkbox = item[5] if len(item) > 5 else None
        depth = min(depth, len(stack))
        del stack[depth:]
        parent = stack[-1] if stack else parent_id
        nid = ops._create_node(tx, name, parent, None, resolve_type(tx, tname, types), notes)
        add_manual(tx, nid, tags)
        if checkbox is not None:
            apply_checkbox(tx, nid, checkbox)
        if depth == 0:
            roots.append(nid)
        stack.append(nid)
    return roots


class Snapshot:
    """Bulk-loaded read-only view of nodes, manual tags and field values, so
    exporters don't issue several queries per node."""

    def __init__(self, store: Store):
        from treenode.core import fields as F

        self.store = store
        self.nodes = {r["id"]: r for r in store.read("SELECT * FROM node")}
        self.tags: dict[int, list[str]] = {}
        for r in store.read("SELECT node_id, tag FROM node_tag WHERE source = 'manual' ORDER BY tag"):
            self.tags.setdefault(r["node_id"], []).append(r["tag"])
        self.adhoc: dict[int, list[F.FieldDef]] = {}
        for r in store.read("SELECT * FROM field_def WHERE owner_kind = 'node' ORDER BY position"):
            self.adhoc.setdefault(r["owner_id"], []).append(F.FieldDef.from_row(r))
        self.values: dict[int, dict[int, object]] = {}
        for r in store.read("SELECT fv.*, fd.kind FROM field_value fv "
                            "JOIN field_def fd ON fd.id = fv.field_def_id"):
            self.values.setdefault(r["node_id"], {})[r["field_def_id"]] = F.from_storage(
                r["kind"], r["value_text"], r["currency_code"])
        self._type_fields: dict[int, list] = {}
        self._type_names: dict[int, str] = {t.id: t.name for t in T.all_types(store)}

    def type_name(self, type_id: int) -> str:
        return self._type_names[type_id]

    def fields(self, nid: int) -> list:
        tid = self.nodes[nid]["type_id"]
        if tid not in self._type_fields:
            self._type_fields[tid] = T.effective_type_fields(self.store, tid)
        return self._type_fields[tid] + self.adhoc.get(nid, [])

    def field_values(self, nid: int) -> list[tuple]:
        """(def, value) for every field of nid that has a value, in field order."""
        vals = self.values.get(nid, {})
        return [(d, vals[d.id]) for d in self.fields(nid) if d.id in vals]
