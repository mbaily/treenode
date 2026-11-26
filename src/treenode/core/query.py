"""Query language for saved searches, `:select` and search results (SPEC §10).

Space-separated terms, all ANDed; a leading `-` negates a term; values with
spaces are double-quoted.

    #tag  #a/*  type:Name  name:text  notes:text  under:"path or name"
    has:field  field=value  field!=value  field<value  <= > >=  field~text
    is:trashed  bareword (= name contains)

Each term is evaluated to a set of node ids (via SQL or the in-memory index)
and the sets are intersected, so queries stay fast at ~100k nodes.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from treenode.core import fields as F
from treenode.core import typesys as T
from treenode.core.fields import Kind
from treenode.core.store import Store
from treenode.core.tags import normalize_tag, tag_matches
from treenode.errors import NotFoundError, ValidationError


class QueryError(ValidationError):
    pass


@dataclass(frozen=True, slots=True)
class Term:
    kind: str           # tag, type, name, notes, under, has, cmp, is
    value: str
    negate: bool = False
    field: str | None = None
    op: str | None = None


# field names may contain spaces when the term is quoted: "unit price>3"
_CMP_RE = re.compile(r"^([^:=<>!~\"]+?)\s*(<=|>=|!=|=|<|>|~)\s*(.*)$", re.S)
_PREFIXES = ("type", "name", "notes", "under", "has", "is")


def tokenize(text: str) -> list[str]:
    """Split on whitespace; double quotes group (and are removed)."""
    tokens: list[str] = []
    cur: list[str] = []
    in_quote = False
    started = False
    for ch in text:
        if ch == '"':
            in_quote = not in_quote
            started = True
        elif ch.isspace() and not in_quote:
            if started:
                tokens.append("".join(cur))
            cur, started = [], False
        else:
            cur.append(ch)
            started = True
    if in_quote:
        raise QueryError("unterminated quote")
    if started:
        tokens.append("".join(cur))
    return tokens


def parse_query(text: str) -> list[Term]:
    terms = []
    for tok in tokenize(text):
        negate = False
        if tok.startswith("-") and len(tok) > 1:
            negate, tok = True, tok[1:]
        terms.append(_parse_term(tok, negate))
    return terms


def _parse_term(tok: str, negate: bool) -> Term:
    if tok.startswith("#"):
        pat = tok[1:]
        nested = pat.endswith("/*")
        try:
            base = normalize_tag(pat[:-2] if nested else pat)
        except ValueError as e:
            raise QueryError(str(e)) from e
        return Term("tag", base + ("/*" if nested else ""), negate)
    prefix, sep, rest = tok.partition(":")
    if sep and prefix.lower() in _PREFIXES:
        p = prefix.lower()
        if not rest:
            raise QueryError(f"{p}: needs a value")
        if p == "is" and rest.lower() != "trashed":
            raise QueryError(f"unknown is:{rest}")
        return Term(p, rest, negate)
    m = _CMP_RE.match(tok)
    if m:
        return Term("cmp", m.group(3), negate, field=m.group(1).strip(), op=m.group(2))
    return Term("name", tok, negate)


# ---- evaluation ----------------------------------------------------------------

def run_query(store: Store, text: str, root: int | None = None) -> list[int]:
    """Matching node ids in tree order. Live nodes only (below `root` if
    given), unless the query contains is:trashed (then trashed nodes only)."""
    terms = parse_query(text)
    idx = store.index
    trashed = any(t.kind == "is" and not t.negate for t in terms)
    if trashed:
        universe = [i for i in idx.entries if idx.is_trashed(i)]
        universe.sort()
    else:
        universe = list(idx.walk(root))
    result = set(universe)
    for t in terms:
        if t.kind == "is":
            continue
        matched = _EVAL[t.kind](store, t, result)
        result = result - matched if t.negate else result & matched
        if not result:
            break
    return [i for i in universe if i in result]


def _eval_tag(store: Store, t: Term, cands: set[int]) -> set[int]:
    out = set()
    for r in store.read("SELECT DISTINCT node_id, tag FROM node_tag"):
        if tag_matches(t.value, r["tag"]):
            out.add(r["node_id"])
    types = set()
    for ty in T.all_types(store):
        if any(tag_matches(t.value, tag) for tag in T.default_tags(store, ty.id)):
            types.add(ty.id)
    if types:
        idx = store.index
        out.update(i for i in cands if idx.get(i).type_id in types)
    return out & cands


def _eval_type(store: Store, t: Term, cands: set[int]) -> set[int]:
    try:
        ty = T.find_type(store, t.value)
    except NotFoundError as e:
        raise QueryError(str(e)) from e
    types = set(T.type_subtree(store, ty.id))
    idx = store.index
    return {i for i in cands if idx.get(i).type_id in types}


def _eval_name(store: Store, t: Term, cands: set[int]) -> set[int]:
    needle = t.value.casefold()
    idx = store.index
    return {i for i in cands if needle in idx.get(i).name.casefold()}


def _eval_notes(store: Store, t: Term, cands: set[int]) -> set[int]:
    needle = t.value.casefold()
    return {r["id"] for r in store.read("SELECT id, notes FROM node WHERE notes != ''")
            if r["id"] in cands and needle in r["notes"].casefold()}


def resolve_node_ref(store: Store, ref: str) -> list[int]:
    """Nodes matching a path ("A/B/C", case-insensitive) or, without '/', a name."""
    idx = store.index
    key = ref.casefold()
    if "/" in ref:
        return [i for i in idx.walk() if idx.path(i).casefold() == key]
    return [i for i in idx.walk() if idx.get(i).name.casefold() == key]


def _eval_under(store: Store, t: Term, cands: set[int]) -> set[int]:
    targets = resolve_node_ref(store, t.value)
    if not targets:
        raise QueryError(f"under: no node {t.value!r}")
    out: set[int] = set()
    for n in targets:
        out.update(store.index.descendants(n))
    return out & cands


def _field_rows(store: Store, name: str) -> list[dict]:
    return store.read(
        "SELECT fv.node_id, fv.value_text, fv.value_num, fv.currency_code, fd.kind "
        "FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
        "WHERE fd.name = ? COLLATE NOCASE", (name,))


def _eval_has(store: Store, t: Term, cands: set[int]) -> set[int]:
    return {r["node_id"] for r in _field_rows(store, t.value)} & cands


_HAS_CODE = re.compile(r"(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])")

_OPS: dict[str, Callable[[Any, Any], bool]] = {
    "=": lambda a, b: a == b, "!=": lambda a, b: a != b,
    "<": lambda a, b: a < b, "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b, ">=": lambda a, b: a >= b,
}


def _comparable(kind: Kind, row: dict, raw: str) -> tuple[Any, Any] | None:
    """(stored, query) values in comparable form, or None if the query value
    does not make sense for this field kind."""
    if kind in (Kind.STRING, Kind.TEXT, Kind.ENUM, Kind.URL):
        return row["value_text"].casefold(), raw.casefold()
    try:
        q = F.parse(kind, raw)
    except ValidationError:
        return None
    if kind is Kind.CURRENCY:
        if _HAS_CODE.search(raw) and q.code != (row["currency_code"] or ""):
            return None  # query named a currency and it differs
        return Decimal(row["value_text"]), q.amount
    lhs = row["value_num"]
    rhs = F.to_storage(kind, q)[1]
    if lhs is None or rhs is None:
        return None
    return lhs, rhs


def _eval_cmp(store: Store, t: Term, cands: set[int]) -> set[int]:
    assert t.field is not None and t.op is not None
    out = set()
    for r in _field_rows(store, t.field):
        if r["node_id"] not in cands:
            continue
        kind = Kind(r["kind"])
        if t.op == "~":
            text = F.canonical_text(kind, F.from_storage(kind, r["value_text"], r["currency_code"]))
            if t.value.casefold() in text.casefold():
                out.add(r["node_id"])
            continue
        pair = _comparable(kind, r, t.value)
        if pair is not None and _OPS[t.op](*pair):
            out.add(r["node_id"])
    return out


_EVAL: dict[str, Callable[[Store, Term, set[int]], set[int]]] = {
    "tag": _eval_tag, "type": _eval_type, "name": _eval_name, "notes": _eval_notes,
    "under": _eval_under, "has": _eval_has, "cmp": _eval_cmp,
}
