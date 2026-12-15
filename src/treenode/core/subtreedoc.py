"""Edit the names and notes of a whole subtree as one plain-text document
($EDITOR in the TUI, the full-screen subtree editor on the web).

Format::

    # comment lines (header only)
    @@@ [12] Garden
    notes for Garden

    @@@   [13] Beds #todo
    notes, any lines (markdown headings too)

    @@@     [14] Tomatoes

    @@@   New child of Garden

One ``@@@`` marker line per node, in tree order. After ``@@@ `` come two
spaces of indent per depth level below the root, the node id in brackets,
and the name. The lines up to the next marker are the node's notes, verbatim
(the one blank separator line before the next marker is dropped). A notes
line that starts with ``@@@`` is written with a leading backslash (each
``\\`` before ``@@@`` is one escape level).

Saving applies changed names and notes, and a marker without ``[id]`` creates
a new node at that place (it may nest under another new node). Removing,
reordering or re-indenting existing sections is rejected. The format is
idempotent: ``parse(render(...))`` reproduces every name and note exactly, so
saving an unchanged document changes nothing.

Mirrored by `frontend/src/lib/domain/subtreedoc.ts` (keep in step).
"""

import re
from dataclasses import dataclass, field

from treenode.core import ops
from treenode.core.store import Store
from treenode.errors import NotFoundError, ValidationError

MARK = "@@@"
_MARK_RE = re.compile(r"^@@@(?: (?P<indent> *)(?:\[(?P<id>-?[0-9]+)\](?: |$))?(?P<name>.*))?$")
_ESCAPED_RE = re.compile(r"^\\*@@@")

HELP = """\
# Subtree notes. One '@@@ [id] name' line per node; its notes follow, verbatim.
# Edit names and notes. Add a node with a '@@@ name' line without [id], indented
# two spaces per level (under the node above it at one level less).
# Removing, reordering or re-indenting existing sections is not supported (use
# the tree). Save to apply as one undo step; save unchanged to cancel.
"""


@dataclass
class Section:
    id: int | None          # None: a new node
    depth: int              # 0 = the subtree root
    name: str
    notes: str
    line: int = 0           # 1-based line of the marker (for errors)


@dataclass
class Create:
    key: int                # index into Plan.creates; parent_new refers to it
    parent_id: int | None   # existing parent, or None when parent_new is set
    parent_new: int | None  # index of a new parent created earlier in this plan
    after_id: int | None    # existing sibling it goes after (None: see after_new)
    after_new: int | None   # new sibling (index) it goes after; both None = first
    name: str
    notes: str


@dataclass
class Plan:
    renames: dict[int, str] = field(default_factory=dict)
    notes: dict[int, str] = field(default_factory=dict)
    creates: list[Create] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.renames or self.notes or self.creates)


# ---- render / parse ---------------------------------------------------------


def _escape(line: str) -> str:
    return "\\" + line if _ESCAPED_RE.match(line) else line


def _unescape(line: str) -> str:
    return line[1:] if line.startswith("\\") and _ESCAPED_RE.match(line) else line


def render_sections(sections: list[Section], error: str | None = None) -> str:
    out: list[str] = []
    if error:
        out += [f"# ERROR: {ln}" for ln in error.splitlines()] + ["#"]
    out += HELP.rstrip("\n").split("\n")
    for s in sections:
        ident = f"[{s.id}] " if s.id is not None else ""
        out.append(f"{MARK} {'  ' * s.depth}{ident}{s.name}")
        if s.notes != "":
            out += [_escape(ln) for ln in s.notes.split("\n")]
        out.append("")
    return "\n".join(out) + "\n"


def subtree_sections(store: Store, root_id: int) -> list[Section]:
    if not store.index.is_live(root_id):
        raise NotFoundError(f"node {root_id} is not in the tree")
    out: list[Section] = []

    def walk(nid: int, depth: int) -> None:
        row = store.get("node", nid)
        assert row is not None
        out.append(Section(nid, depth, row["name"], row["notes"]))
        for c in store.index.children(nid):
            walk(c, depth + 1)

    walk(root_id, 0)
    return out


def render(store: Store, root_id: int, error: str | None = None) -> str:
    return render_sections(subtree_sections(store, root_id), error)


def parse(text: str) -> list[Section]:
    text = text.replace("\r\n", "\n")
    if text.endswith("\n"):
        text = text[:-1]
    lines = text.split("\n")
    sections: list[Section] = []
    bodies: list[list[str]] = []
    for no, line in enumerate(lines, 1):
        m = _MARK_RE.match(line)
        if m is None:
            if not sections:
                if line.strip() and not line.lstrip().startswith("#"):
                    raise ValidationError(
                        f"line {no}: text before the first '@@@' line (comments start with '#')")
                continue
            bodies[-1].append(_unescape(line))
            continue
        indent = m.group("indent") or ""
        if len(indent) % 2:
            raise ValidationError(f"line {no}: indent with two spaces per level")
        name = m.group("name") or ""
        if not name.strip():
            raise ValidationError(f"line {no}: a '@@@' line needs a node name")
        sid = m.group("id")
        sections.append(Section(int(sid) if sid else None, len(indent) // 2, name, "", no))
        bodies.append([])
    for s, body in zip(sections, bodies):
        if body and body[-1] == "":
            body = body[:-1]          # the blank separator before the next marker
        s.notes = "\n".join(body)
    return sections


# ---- plan / apply -----------------------------------------------------------


def _where(s: Section) -> str:
    return f"line {s.line}: " if s.line else ""


def plan(store: Store, root_id: int, doc: list[Section],
         base: list[Section] | None = None) -> Plan:
    """Work out what saving `doc` changes. `base` is the document as it was
    rendered (default: the subtree now); only names/notes that differ from it
    are written, so concurrent edits elsewhere in the subtree survive."""
    if base is None:
        base = subtree_sections(store, root_id)
    if not doc:
        raise ValidationError("the document has no '@@@' lines")
    first = doc[0]
    if first.id != root_id or first.depth != 0:
        raise ValidationError(f"{_where(first)}the first section must be '[{root_id}]' with no indent")
    base_by_id = {s.id: s for s in base}
    base_parent: dict[int, int | None] = {}
    stack: list[int] = []
    for s in base:
        assert s.id is not None
        del stack[s.depth:]
        base_parent[s.id] = stack[-1] if stack else None
        stack.append(s.id)

    out = Plan()
    seen: set[int] = set()
    # Per depth: ("old", id) / ("new", index) of the open section at that depth.
    open_at: list[tuple[str, int]] = []
    # Last section seen under each parent key, for sibling placement.
    last_child: dict[tuple[str, int], tuple[str, int]] = {}
    prev_depth = -1
    order: list[int] = []
    for s in doc:
        if s.depth > prev_depth + 1:
            raise ValidationError(f"{_where(s)}indented more than one level below the line above")
        if s is not first and s.depth == 0:
            raise ValidationError(f"{_where(s)}only the first section can have no indent")
        prev_depth = s.depth
        del open_at[s.depth:]
        parent = open_at[-1] if open_at else None
        if s.id is not None:
            if s.id in seen:
                raise ValidationError(f"{_where(s)}[{s.id}] appears twice")
            seen.add(s.id)
            b = base_by_id.get(s.id)
            if b is None:
                raise ValidationError(f"{_where(s)}[{s.id}] is not in this subtree")
            want_parent = base_parent[s.id]
            if s is not first and (parent is None or parent != ("old", want_parent)):
                raise ValidationError(
                    f"{_where(s)}[{s.id}] {b.name!r} moved to another parent; moving nodes is not supported")
            if not s.name.strip():
                raise ValidationError(f"{_where(s)}name cannot be empty")
            if s.name != b.name:
                out.renames[s.id] = s.name
            if s.notes != b.notes:
                out.notes[s.id] = s.notes
            order.append(s.id)
            ref: tuple[str, int] = ("old", s.id)
        else:
            assert parent is not None
            prev = last_child.get(parent)
            c = Create(
                key=len(out.creates),
                parent_id=parent[1] if parent[0] == "old" else None,
                parent_new=parent[1] if parent[0] == "new" else None,
                after_id=prev[1] if prev and prev[0] == "old" else None,
                after_new=prev[1] if prev and prev[0] == "new" else None,
                name=s.name, notes=s.notes,
            )
            out.creates.append(c)
            ref = ("new", c.key)
        if parent is not None:
            last_child[parent] = ref
        open_at.append(ref)
    missing = [s for s in base if s.id not in seen]
    if missing:
        names = ", ".join(f"[{s.id}] {s.name!r}" for s in missing[:3])
        more = f" and {len(missing) - 3} more" if len(missing) > 3 else ""
        raise ValidationError(
            f"sections removed: {names}{more}; deleting nodes is not supported here (use the tree)")
    if order != [s.id for s in base]:
        raise ValidationError("existing sections were reordered; reordering is not supported (use the tree)")
    return out


def apply_plan(store: Store, p: Plan) -> list[int]:
    """Apply as one undo step (call inside an action to group). Returns new
    node ids in plan order. Nodes deleted meanwhile are skipped."""
    created: list[int | None] = []
    with store.action("Edit subtree notes") as tx:
        applied_renames: dict[str, str] = {}
        applied_notes: dict[str, str] = {}
        creates_payload: list[dict[str, object]] = []
        with tx.suppress_sync():
            for nid, name in p.renames.items():
                if store.index.is_live(nid):
                    ops.rename_node(store, nid, name)
                    applied_renames[str(nid)] = name
            for nid, notes in p.notes.items():
                if store.index.is_live(nid):
                    ops.set_notes(store, nid, notes)
                    applied_notes[str(nid)] = notes
            for c in p.creates:
                parent = created[c.parent_new] if c.parent_new is not None else c.parent_id
                if parent is None or not store.index.is_live(parent):
                    created.append(None)
                    continue
                after = created[c.after_new] if c.after_new is not None else c.after_id
                kids = store.index.children(parent)
                pos = kids.index(after) + 1 if after is not None and after in kids else (
                    len(kids) if after is not None else 0)
                nid = ops.create_node(store, c.name, parent, pos, notes=c.notes)
                created.append(nid)
                row = tx.get("node", nid)
                creates_payload.append({
                    "parent_id": parent,
                    "after_id": after,
                    "name": c.name,
                    "notes": c.notes,
                    "type_id": row["type_id"] if row is not None else None,
                    "temp_id": nid,
                })
        if applied_renames or applied_notes or creates_payload:
            tx.emit_sync("node.edit_subtree", {
                "renames": applied_renames,
                "notes": applied_notes,
                "creates": creates_payload,
            })
    return [i for i in created if i is not None]


def _resolve_sections(store: Store, secs: list[Section]) -> list[Section]:
    if not store.is_replica:
        return secs
    return [
        Section(
            id=store.resolve_entity_id("node", s.id) if s.id is not None else None,
            depth=s.depth,
            name=s.name,
            notes=s.notes,
            line=s.line,
        )
        for s in secs
    ]


def apply(store: Store, root_id: int, doc: list[Section],
          base: list[Section] | None = None) -> bool:
    """Apply a parsed document as one undo step. Returns True if anything changed."""
    root_id = store.resolve_entity_id("node", root_id)
    doc = _resolve_sections(store, doc)
    if base is not None:
        base = _resolve_sections(store, base)
    p = plan(store, root_id, doc, base)
    if p.empty:
        return False
    apply_plan(store, p)
    return True
