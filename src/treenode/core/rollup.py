"""Subtree aggregates of fields marked with a rollup (SPEC §6.4)."""

from dataclasses import dataclass
from decimal import Decimal

from treenode.core.fields import Kind
from treenode.core.store import Store


@dataclass(slots=True)
class Rollup:
    field: str
    func: str                                   # sum|count|avg|min|max
    value: Decimal | int | dict[str, Decimal] | None   # dict = per currency code
    count: int                                  # descendants with a value

    def format(self) -> str:
        v = self.value
        if v is None:
            return "—"
        if isinstance(v, dict):
            return " + ".join(f"{amt:,} {code}".strip() for code, amt in sorted(v.items()))
        if isinstance(v, Decimal):
            return f"{v.normalize():,f}" if v == v.to_integral() else f"{v:,}"
        return str(v)


def _rollup_defs(store: Store) -> dict[tuple[str, str], list[int]]:
    """(field name casefolded, func) -> base def ids whose values count."""
    out: dict[tuple[str, str], list[int]] = {}
    for r in store.read(
            "SELECT id, name, rollup, overrides_def_id FROM field_def "
            "WHERE rollup IS NOT NULL AND rollup != 'none'"):
        key = (r["name"].casefold(), r["rollup"])
        out.setdefault(key, []).append(r["overrides_def_id"] or r["id"])
    return out


def rollups(store: Store, node_id: int) -> list[Rollup]:
    """Aggregates over node_id's live descendants for every rolled-up field name."""
    desc = set(store.index.walk(node_id))
    out = []
    for (_, func), def_ids in sorted(_rollup_defs(store).items()):
        names = store.read(
            f"SELECT DISTINCT name FROM field_def WHERE id IN ({','.join('?' * len(def_ids))})",
            def_ids)
        if not names:
            continue
        # values of every def sharing this name are aggregated together
        rows = store.read(
            "SELECT fv.node_id, fv.value_text, fv.currency_code, fd.kind "
            "FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
            "WHERE fd.name = ? COLLATE NOCASE", (names[0]["name"],))
        rows = [r for r in rows if r["node_id"] in desc]
        out.append(_aggregate(names[0]["name"], func, rows))
    return out


def _aggregate(name: str, func: str, rows: list[dict]) -> Rollup:
    if func == "count":
        count = len(rows)
        return Rollup(name, func, count, count)
    nums = [r for r in rows if r["kind"] in (Kind.INTEGER, Kind.FLOAT, Kind.CURRENCY)]
    if not nums:
        return Rollup(name, func, None, 0)
    groups: dict[str, list[Decimal]] = {}
    for r in nums:
        code = r["currency_code"] if r["kind"] == Kind.CURRENCY else ""
        groups.setdefault(code or "", []).append(Decimal(r["value_text"]))
    agg = {code: _apply(func, vals) for code, vals in groups.items()}
    if set(agg) == {""}:
        return Rollup(name, func, agg[""], len(nums))
    return Rollup(name, func, agg, len(nums))


def _apply(func: str, vals: list[Decimal]) -> Decimal:
    match func:
        case "sum":
            return sum(vals, Decimal(0))
        case "avg":
            return sum(vals, Decimal(0)) / len(vals)
        case "min":
            return min(vals)
        case "max":
            return max(vals)
    raise ValueError(func)
