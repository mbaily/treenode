"""Indented plain text: one node name per line, 2 spaces per level.
Also the clipboard format (SPEC §11.2)."""

from treenode.core.store import Store, Tx
from treenode.io.common import build_from_items, export_roots, parse_indented, walk_with_depth


def export(store: Store, roots: list[int] | None = None) -> str:
    idx = store.index
    lines = ["  " * d + idx.get(n).name for n, d in walk_with_depth(store, export_roots(store, roots))]
    return "\n".join(lines) + ("\n" if lines else "")


def import_(tx: Tx, text: str, parent_id: int | None) -> list[int]:
    items = [(d, name, "", [], None) for d, name in parse_indented(text.splitlines())]
    return build_from_items(tx, items, parent_id)
