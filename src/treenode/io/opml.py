"""OPML 2.0: names in `text`, notes in `_note`, type in `treenode_type`,
manual tags (space-separated) in `_tags`."""

import xml.etree.ElementTree as ET

from treenode.core.store import Store, Tx
from treenode.db.schema import ROOT_TYPE_ID
from treenode.errors import ValidationError
from treenode.io.common import build_from_items, export_roots, manual_tags, type_name


def export(store: Store, roots: list[int] | None = None) -> str:
    opml = ET.Element("opml", version="2.0")
    head = ET.SubElement(opml, "head")
    ET.SubElement(head, "title").text = store.path.stem if store.path else "treenode"
    body = ET.SubElement(opml, "body")

    def add(parent: ET.Element, nid: int) -> None:
        row = store.get("node", nid)
        assert row is not None
        el = ET.SubElement(parent, "outline", text=row["name"])
        if row["notes"]:
            el.set("_note", row["notes"])
        if row["type_id"] != ROOT_TYPE_ID:
            el.set("treenode_type", type_name(store, row["type_id"]))
        tags = manual_tags(store, nid)
        if tags:
            el.set("_tags", " ".join(tags))
        for c in store.index.children(nid):
            add(el, c)

    for r in export_roots(store, roots):
        add(body, r)
    ET.indent(opml)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(opml, encoding="unicode") + "\n"


def import_(tx: Tx, text: str, parent_id: int | None) -> list[int]:
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ValidationError(f"invalid OPML: {e}") from e
    body = root.find("body")
    if body is None:
        raise ValidationError("invalid OPML: no <body>")
    items: list = []

    def visit(el: ET.Element, depth: int) -> None:
        for o in el.findall("outline"):
            name = (o.get("text") or o.get("title") or "").strip() or "(untitled)"
            name = " ".join(name.splitlines())
            items.append((depth, name, o.get("_note", ""), (o.get("_tags") or "").split(),
                          o.get("treenode_type")))
            visit(o, depth + 1)

    visit(body, 0)
    return build_from_items(tx, items, parent_id)
