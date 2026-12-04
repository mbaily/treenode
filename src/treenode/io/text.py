"""Indented plain text: one node name per line, 2 spaces per level.
Also the clipboard format (SPEC §11.2). Import strips a leading bullet
(`- `, `* `, `+ `, `• `) and optional checkbox (`[ ] `, `[x] `, `[X] `, `[c] `, `[C] `),
so a name that starts with one is written with a backslash before it (`\\- x`,
`\\[ ] x`), which the import removes. Keep in step with
pasteOutline / exportSubtreeText in frontend/src/lib/domain/ops.ts."""

from treenode.core.store import Store, Tx
from treenode.io.common import (build_from_items, escape_bullet, escape_checkbox, export_roots,
                                parse_indented, strip_checkbox, walk_with_depth)


def export(store: Store, roots: list[int] | None = None) -> str:
    idx = store.index
    lines = ["  " * d + escape_checkbox(escape_bullet(idx.get(n).name))
             for n, d in walk_with_depth(store, export_roots(store, roots))]
    return "\n".join(lines) + ("\n" if lines else "")


def import_(tx: Tx, text: str, parent_id: int | None) -> list[int]:
    # split like the web client (not str.splitlines, which also splits on \v, \x1c, U+2028...)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    items = []
    for d, raw_name in parse_indented(lines):
        name, cb = strip_checkbox(raw_name)
        items.append((d, name, "", [], None, cb))
    return build_from_items(tx, items, parent_id)
