"""Markdown outline: nested bullet list, notes as indented paragraphs under
their bullet. Import also understands ATX headings and ordered lists."""

import re
import textwrap

from treenode.core.store import Store, Tx
from treenode.io.common import build_from_items, export_roots, walk_with_depth

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)(?:[-*+•]|\d+[.)])\s+(.*)$")


def export(store: Store, roots: list[int] | None = None) -> str:
    out = []
    for nid, d in walk_with_depth(store, export_roots(store, roots)):
        row = store.get("node", nid)
        assert row is not None
        pad = "  " * d
        out.append(f"{pad}- {row['name']}")
        if row["notes"]:
            for line in row["notes"].rstrip("\n").split("\n"):
                out.append(f"{pad}  {line}" if line.strip() else "")
    return "\n".join(out) + ("\n" if out else "")


def import_(tx: Tx, text: str, parent_id: int | None) -> list[int]:
    # stack entries: (key, depth) where key = (0, heading level) or (1, indent)
    stack: list[tuple[int, int]] = []
    items: list[list] = []  # [depth, name, notes_lines]
    for raw in text.expandtabs(4).splitlines():
        line = raw.rstrip()
        h = _HEADING.match(line)
        b = None if h else _BULLET.match(line)
        if (h and h.group(2).strip()) or (b and b.group(2).strip()):
            key = (0, len(h.group(1))) if h else (1, len(b.group(1)))  # type: ignore[union-attr]
            name = (h.group(2) if h else b.group(2)).strip()  # type: ignore[union-attr]
            while stack and stack[-1] >= key:
                stack.pop()
            items.append([len(stack), name, []])
            stack.append(key)
        elif items:
            items[-1][2].append(line)
        elif line.strip():
            items.append([0, line.strip(), []])
            stack = []
    built = []
    for depth, name, notes in items:
        body = textwrap.dedent("\n".join(notes)).strip("\n")
        built.append((depth, name, body, [], None))
    return build_from_items(tx, built, parent_id)
