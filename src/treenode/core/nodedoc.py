"""Edit a node's name, manual tags, notes and text fields as one plain-text
document (for $EDITOR).

Format::

    # comment lines (header only)
    Name: Buy milk #shopping
    Tags: #home #errand

    @@@ notes
    free text, any lines (may start with #tags)

    @@@ field: where
    at the shop

The header holds `Name:` and `Tags:` lines (and `#` comments / blank lines).
Each `@@@` line starts a section whose body is taken verbatim (one trailing
blank line before the next marker is dropped; a body line starting with `@@@`
is written with a backslash before it, as in core/subtreedoc.py). Single-line field kinds must
stay on one line; an empty body clears the field.
"""

from dataclasses import dataclass, field

from treenode.core import fields as F
from treenode.core import ops
from treenode.core import subtreedoc as SD
from treenode.core.fields import Kind
from treenode.core.store import Store
from treenode.core.tags import normalize_tag
from treenode.errors import NotFoundError, ValidationError

MARK = "@@@ "
EDITABLE_KINDS = (Kind.STRING, Kind.TEXT, Kind.URL)
SINGLE_LINE = (Kind.STRING, Kind.URL)

HELP = """\
# Edit this node, save and quit to apply (one undo step).
# Quit without saving changes to cancel.
# Name and Tags are single lines; Tags are manual tags (parsed tags come from the text).
# Each '@@@' section's body is used verbatim; an empty field body clears the field.
"""


@dataclass
class NodeDoc:
    name: str
    tags: list[str]
    notes: str
    fields: dict[str, str] = field(default_factory=dict)  # field name -> text


def editable_fields(store: Store, node_id: int) -> list[F.FieldDef]:
    return [d for d in ops.node_fields(store, node_id) if d.kind in EDITABLE_KINDS]


def render(store: Store, node_id: int, error: str | None = None) -> str:
    node = store.get("node", node_id)
    if node is None:
        raise NotFoundError(f"node {node_id} not found")
    tags = [r["tag"] for r in store.read(
        "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual' ORDER BY tag",
        (node_id,))]
    vals = ops.node_values(store, node_id)
    out = []
    if error:
        out += [f"# ERROR: {line}" for line in error.splitlines()] + ["#"]
    out.append(HELP)
    out.append(f"Name: {node['name']}")
    out.append("Tags: " + " ".join("#" + t for t in tags))
    out.append("")
    out.append(MARK + "notes")
    out.append(_escape_body(node["notes"]))
    for d in editable_fields(store, node_id):
        out.append("")
        out.append(f"{MARK}field: {d.name}")
        out.append(_escape_body(vals.get(d.id, "")))
    text = "\n".join(out)
    return text if text.endswith("\n") else text + "\n"


def _escape_body(body: str) -> str:
    return "\n".join(SD._escape(ln) for ln in body.split("\n"))


def _same_text(body: str, current: str | None) -> bool:
    """Trailing newlines are not shown reliably by editors: ignore them."""
    return current is not None and body.rstrip("\n") == current.rstrip("\n")


def parse(text: str) -> NodeDoc:
    # split on \n only (str.splitlines would also split notes at \v, U+2028...)
    text = text.replace("\r\n", "\n")
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    name = tags = None
    i = 0
    while i < len(lines) and not lines[i].startswith(MARK):
        line = lines[i]
        i += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise ValidationError(f"header line {i}: expected 'Name:' or 'Tags:', got {line!r}")
        match key.strip().lower():
            case "name":
                name = value.strip()
            case "tags":
                tags = value.split()
            case other:
                raise ValidationError(f"header line {i}: unknown key {other!r}")
    if name is None:
        raise ValidationError("missing 'Name:' line")
    doc = NodeDoc(name=name, tags=tags or [], notes="")
    sections: list[tuple[str, list[str]]] = []
    for line in lines[i:]:
        if line.startswith(MARK):
            sections.append((line[len(MARK):].strip(), []))
        else:
            sections[-1][1].append(SD._unescape(line))
    seen_notes = False
    for idx, (head, body_lines) in enumerate(sections):
        if body_lines and body_lines[-1] == "" and idx < len(sections) - 1:
            body_lines = body_lines[:-1]   # blank separator before next marker
        body = "\n".join(body_lines).rstrip("\n")
        if head == "notes":
            if seen_notes:
                raise ValidationError("more than one '@@@ notes' section")
            seen_notes = True
            doc.notes = body
        elif head.startswith("field:"):
            fname = head[len("field:"):].strip()
            if not fname:
                raise ValidationError("'@@@ field:' needs a field name")
            if fname.casefold() in {k.casefold() for k in doc.fields}:
                raise ValidationError(f"field {fname!r} appears twice")
            doc.fields[fname] = body
        else:
            raise ValidationError(f"unknown section '@@@ {head}' (use 'notes' or 'field: NAME')")
    return doc


def apply(store: Store, node_id: int, doc: NodeDoc) -> bool:
    """Apply a parsed document as one undo step. Returns True if anything changed."""
    node_id = store.resolve_entity_id("node", node_id)
    defs = {d.name.casefold(): d for d in editable_fields(store, node_id)}
    for fname, body in doc.fields.items():
        d = defs.get(fname.casefold())
        if d is None:
            raise ValidationError(f"no text field named {fname!r} on this node")
        if d.kind in SINGLE_LINE and "\n" in body:
            raise ValidationError(f"field {d.name!r} must be a single line")
    want_tags = [normalize_tag(t) for t in doc.tags]
    changed = False
    with store.action("Edit in editor"):
        node = store.get("node", node_id)
        if node is None:
            raise NotFoundError(f"node {node_id} not found")
        if doc.name != node["name"]:
            ops.rename_node(store, node_id, doc.name)
            changed = True
        if not _same_text(doc.notes, node["notes"]):
            ops.set_notes(store, node_id, doc.notes)
            changed = True
        have = [r["tag"] for r in store.read(
            "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual'", (node_id,))]
        rem = [t for t in have if t not in want_tags]
        add = [t for t in want_tags if t not in have]
        if rem:
            ops.remove_manual_tags(store, [node_id], rem)
        if add:
            ops.add_manual_tags(store, [node_id], add)
        changed = changed or bool(rem or add)
        vals = ops.node_values(store, node_id)
        for fname, body in doc.fields.items():
            d = defs[fname.casefold()]
            current = vals.get(d.id)
            if body == "":
                if current is not None:
                    ops.clear_field_value(store, node_id, d.id)
                    changed = True
            elif not _same_text(body, current):
                ops.set_field_value(store, node_id, d.id, body)
                changed = True
    return changed
