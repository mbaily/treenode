"""Type tree queries and inheritance resolution (SPEC §5).

Functions take any reader (Store or Tx) exposing `read`/`read_one`."""

import json
from dataclasses import dataclass, replace
from typing import Any, Protocol

from treenode.core.fields import OPTION_KEYS, FieldDef
from treenode.errors import NotFoundError


class Reader(Protocol):
    def read(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]: ...
    def read_one(self, sql: str, params: tuple | list = ()) -> dict[str, Any] | None: ...


@dataclass(slots=True)
class TypeInfo:
    id: int
    parent_id: int | None
    position: int
    name: str
    icon: str | None
    color: str | None
    builtin: bool
    child_type_id: int | None = None

    @classmethod
    def from_row(cls, r: dict) -> "TypeInfo":
        return cls(r["id"], r["parent_id"], r["position"], r["name"], r["icon"],
                   r["color"], bool(r["builtin"]), r.get("child_type_id"))


def get_type(db: Reader, type_id: int) -> TypeInfo:
    r = db.read_one("SELECT * FROM type WHERE id = ?", (type_id,))
    if r is None:
        raise NotFoundError(f"type {type_id} not found")
    return TypeInfo.from_row(r)


def find_type(db: Reader, name: str) -> TypeInfo:
    r = db.read_one("SELECT * FROM type WHERE name = ? COLLATE NOCASE", (name,))
    if r is None:
        raise NotFoundError(f"no type named {name!r}")
    return TypeInfo.from_row(r)


def all_types(db: Reader) -> list[TypeInfo]:
    return [TypeInfo.from_row(r) for r in db.read("SELECT * FROM type ORDER BY parent_id, position")]


def child_types(db: Reader, type_id: int | None) -> list[TypeInfo]:
    return [TypeInfo.from_row(r) for r in db.read(
        "SELECT * FROM type WHERE parent_id IS ? ORDER BY position", (type_id,))]


def type_chain(db: Reader, type_id: int) -> list[TypeInfo]:
    """Ancestors and self, root first."""
    chain = []
    tid: int | None = type_id
    while tid is not None:
        t = get_type(db, tid)
        chain.append(t)
        tid = t.parent_id
    chain.reverse()
    return chain


def type_subtree(db: Reader, type_id: int) -> list[int]:
    """type_id and all descendant type ids."""
    out = [type_id]
    i = 0
    while i < len(out):
        out.extend(r["id"] for r in db.read("SELECT id FROM type WHERE parent_id = ?", (out[i],)))
        i += 1
    return out


def own_field_defs(db: Reader, owner_kind: str, owner_id: int) -> list[FieldDef]:
    """Defs owned directly (including override rows for types)."""
    return [FieldDef.from_row(r) for r in db.read(
        "SELECT * FROM field_def WHERE owner_kind = ? AND owner_id = ? ORDER BY position",
        (owner_kind, owner_id))]


def effective_type_fields(db: Reader, type_id: int) -> list[FieldDef]:
    """All fields a node of this type has: ancestors' first, then own, with
    subtype overrides of options merged in (nearest override wins). The
    returned defs carry the *base* def id, which is what values reference."""
    base: list[FieldDef] = []
    overrides: dict[int, FieldDef] = {}
    for t in type_chain(db, type_id):
        for d in own_field_defs(db, "type", t.id):
            if d.overrides_def_id is None:
                base.append(d)
            else:
                overrides[d.overrides_def_id] = d
    out = []
    for d in base:
        o = overrides.get(d.id)
        if o is not None:
            d = replace(d, **{k: getattr(o, k) for k in OPTION_KEYS})
        out.append(d)
    return out


def effective_icon(db: Reader, type_id: int) -> str | None:
    for t in reversed(type_chain(db, type_id)):
        if t.icon:
            return t.icon
    return None


def effective_color(db: Reader, type_id: int) -> str | None:
    for t in reversed(type_chain(db, type_id)):
        if t.color:
            return t.color
    return None


def effective_child_type(db: Reader, type_id: int) -> int | None:
    """Type for new children of a node of this type: the nearest setting up
    the inheritance chain, or None (plain Node)."""
    for t in reversed(type_chain(db, type_id)):
        if t.child_type_id is not None:
            return t.child_type_id
    return None


def own_default_tags(db: Reader, type_id: int) -> list[str]:
    return [r["tag"] for r in db.read(
        "SELECT tag FROM type_default_tag WHERE type_id = ? ORDER BY tag", (type_id,))]


def default_tags(db: Reader, type_id: int) -> set[str]:
    """Union of default tags along the inheritance chain."""
    out: set[str] = set()
    for t in type_chain(db, type_id):
        out.update(own_default_tags(db, t.id))
    return out


def def_options_row(opts: dict) -> dict:
    """Convert option kwargs to DB column values."""
    row = {}
    for k in OPTION_KEYS:
        if k in opts:
            v = opts[k]
            if k == "enum_values" and v is not None:
                v = json.dumps(v)
            if k in ("required", "allow_cancelled"):
                v = int(bool(v))
            row[k] = v
    return row
