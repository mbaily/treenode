"""Markdown outline: nested bullet list, notes as indented paragraphs under
their bullet. Import also understands ATX headings and ordered lists.

Notes keep their text exactly, except that blank (whitespace-only) lines come
back empty and leading/trailing blank lines are dropped. A notes line that
would read as a list item (`- x`, `1. x`) is written with a backslash before
it (`\\- x`, like Markdown's own escape; an existing leading backslash gets one
more) and the import removes one. Keep in step with
frontend/src/lib/domain/io_formats.ts."""

import re
import textwrap

from treenode.core.store import Store, Tx
from treenode.io.common import (build_from_items, escape_checkbox, export_roots,
                                strip_checkbox, walk_with_depth)

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)(?:[-*+•]|[0-9]+[.)])\s+(.*)$")
# A notes line that is a list item once leading backslashes are removed.
_ESCAPABLE = re.compile(r"^(\s*)(\\*)((?:[-*+•]|[0-9]+[.)])\s+\S)")


def _escape_note(line: str) -> str:
    m = _ESCAPABLE.match(line)
    return line[:m.end(1)] + "\\" + line[m.end(1):] if m else line


def _unescape_note(line: str) -> str:
    m = _ESCAPABLE.match(line)
    return line[:m.end(1)] + line[m.end(1) + 1:] if m and m.group(2) else line


def _content_lines(raws: list[str], col: int) -> list[str]:
    """Notes under a bullet whose text starts at column `col`: drop that much
    indentation, keep the rest of each line as it is."""
    out = []
    for raw in raws:
        if not raw.strip():
            out.append("")
            continue
        lead = len(raw) - len(raw.lstrip(" "))
        if lead >= col:
            out.append(raw[col:])
        else:
            line = raw.expandtabs(4)
            out.append(line[min(col, len(line) - len(line.lstrip())):])
    return out


def export(store: Store, roots: list[int] | None = None) -> str:
    out = []
    for nid, d in walk_with_depth(store, export_roots(store, roots)):
        row = store.get("node", nid)
        assert row is not None
        pad = "  " * d
        out.append(f"{pad}- {escape_checkbox(row['name'])}")
        if row["notes"]:
            for line in row["notes"].rstrip("\n").split("\n"):
                out.append(f"{pad}  {_escape_note(line)}" if line.strip() else "")
    return "\n".join(out) + ("\n" if out else "")


def import_(tx: Tx, text: str, parent_id: int | None) -> list[int]:
    # stack entries: (key, depth) where key = (0, heading level) or (1, indent)
    stack: list[tuple[int, int]] = []
    items: list[list] = []  # [depth, name, raw notes lines, content column or None]
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.expandtabs(4).rstrip()
        h = _HEADING.match(line)
        b = None if h else _BULLET.match(line)
        if (h and h.group(2).strip()) or (b and b.group(2).strip()):
            key = (0, len(h.group(1))) if h else (1, len(b.group(1)))  # type: ignore[union-attr]
            # the name from the line as written (tabs inside it kept)
            m = (_HEADING if h else _BULLET).match(raw.rstrip())
            name = (m or h or b).group(2).strip()  # type: ignore[union-attr]
            while stack and stack[-1] >= key:
                stack.pop()
            items.append([len(stack), name, [], b.start(2) if b else None])
            stack.append(key)
        elif items:
            items[-1][2].append(raw)
        elif line.strip():
            items.append([0, line.strip(), [], None])
            stack = []
    built = []
    for depth, name, raws, col in items:
        if col is None:
            lines = textwrap.dedent("\n".join(r.expandtabs(4).rstrip() for r in raws)).split("\n")
        else:
            lines = _content_lines(raws, col)
        body = "\n".join(_unescape_note(ln) for ln in lines).strip("\n")
        clean_name, cb = strip_checkbox(name)
        built.append((depth, clean_name, body, [], None, cb))
    return build_from_items(tx, built, parent_id)
