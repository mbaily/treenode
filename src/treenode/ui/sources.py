"""Adapters exposing the node tree and the type tree to TreeView."""

from rich.style import Style
from rich.text import Text

from treenode.config import Config
from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core import versioning
from treenode.core.store import Store
from treenode.errors import TreenodeError


def safe_style(color: str | None) -> Style:
    if not color:
        return Style()
    try:
        return Style.parse(color)
    except Exception:
        return Style()


class TypeStyles:
    """Cache of effective icon/colour per type id (cleared on refresh)."""

    def __init__(self, store: Store):
        self.store = store
        self._cache: dict[int, tuple[str | None, Style, set[str]]] = {}

    def clear(self) -> None:
        self._cache.clear()

    def get(self, type_id: int) -> tuple[str | None, Style, set[str]]:
        if type_id not in self._cache:
            try:
                self._cache[type_id] = (T.effective_icon(self.store, type_id),
                                        safe_style(T.effective_color(self.store, type_id)),
                                        T.default_tags(self.store, type_id))
            except TreenodeError:
                self._cache[type_id] = (None, Style(), set())
        return self._cache[type_id]


class NodeSource:
    def __init__(self, store: Store, config: Config):
        self.store = store
        self.config = config
        self.types = TypeStyles(store)
        self.checkbox_cache: dict = {}
        self.active_branches: dict[int, str] = {}
        self.check_slots = 0
        self._session: dict[int, bool] = {}   # fold state when read-only

    def children(self, item_id: int | None) -> list[int]:
        return self.store.index.children(item_id)

    def has_children(self, item_id: int) -> bool:
        return self.store.index.has_children(item_id)

    def parent(self, item_id: int) -> int | None:
        return self.store.index.get(item_id).parent_id

    def exists(self, item_id: int) -> bool:
        return self.store.index.is_live(item_id)

    def expanded_ids(self) -> set[int]:
        self.types.clear()
        self.checkbox_cache.clear()
        ids = {r["id"] for r in self.store.read("SELECT id FROM node WHERE expanded = 1")}
        for i, e in self._session.items():
            (ids.add if e else ids.discard)(i)
        return ids

    def prepare(self, visible: list[int]) -> None:
        """Before labels are drawn: room for the most checkboxes any visible
        row has, so names line up between siblings."""
        self.active_branches = versioning.active_non_main_branches(self.store)
        self.check_slots = max((len(ops.checkbox_states(self.store, i, self.checkbox_cache))
                                for i in visible), default=0)

    def set_expanded(self, item_id: int, expanded: bool) -> None:
        if self.store.readonly:
            self._session[item_id] = expanded
        else:
            ops.set_expanded(self.store, item_id, expanded)

    def label(self, item_id: int) -> Text:
        store = self.store
        e = store.index.get(item_id)
        icon, style, type_tags = self.types.get(e.type_id)
        t = Text()
        boxes = ops.checkbox_states(store, item_id, self.checkbox_cache)
        t.append("  " * max(0, self.check_slots - len(boxes)))   # keep names aligned
        for _, state in boxes:
            if state == F.CANCELLED:
                t.append("☒ ", style="bold red")
            elif state:
                t.append("☑ ", style="bold green")
            else:
                t.append("☐ ")
        if icon:
            t.append(icon + " ", style=style)
        t.append(e.name, style=style)
        if item_id in self.active_branches:
            t.append(f"  [⎇ {self.active_branches[item_id]}]", style="bold cyan")
        tree_cfg = self.config["tree"]
        tags = {r["tag"] for r in store.read(
            "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual'", (item_id,))}
        tags |= type_tags
        if tree_cfg.get("show_tags") and tags:
            t.append("  " + " ".join("#" + x for x in sorted(tags)), style="dim italic")
        row_fields = [n.casefold() for n in tree_cfg.get("row_fields") or []]
        if row_fields:
            vals = ops.node_values(store, item_id)
            parts = []
            for d in ops.node_fields(store, item_id):
                if d.name.casefold() in row_fields and d.id in vals:
                    parts.append(f"{d.name}={F.format_value(d.kind, vals[d.id])}")
            if parts:
                t.append("  " + "  ".join(parts), style="cyan")
        if ops.missing_required(store, item_id):
            t.append("  !", style="bold red")
        return t


class TypeSource:
    def __init__(self, store: Store):
        self.store = store
        self._collapsed: set[int] = set()

    def children(self, item_id: int | None) -> list[int]:
        return [t.id for t in T.child_types(self.store, item_id)]

    def has_children(self, item_id: int) -> bool:
        return bool(self.children(item_id))

    def parent(self, item_id: int) -> int | None:
        return T.get_type(self.store, item_id).parent_id

    def exists(self, item_id: int) -> bool:
        return self.store.read_one("SELECT 1 FROM type WHERE id = ?", (item_id,)) is not None

    def expanded_ids(self) -> set[int]:
        return {r["id"] for r in self.store.read("SELECT id FROM type")} - self._collapsed

    def set_expanded(self, item_id: int, expanded: bool) -> None:
        (self._collapsed.discard if expanded else self._collapsed.add)(item_id)

    def label(self, item_id: int) -> Text:
        t = T.get_type(self.store, item_id)
        style = safe_style(T.effective_color(self.store, item_id))
        icon = T.effective_icon(self.store, item_id)
        out = Text()
        if icon:
            out.append(icon + " ", style=style)
        out.append(t.name, style=style + Style(bold=t.builtin))
        own = [d for d in T.own_field_defs(self.store, "type", item_id) if d.overrides_def_id is None]
        if own:
            out.append("  " + ", ".join(f"{d.name}:{d.kind.value}" for d in own), style="dim")
        if t.child_type_id:
            out.append(f"  children: {T.get_type(self.store, t.child_type_id).name}", style="dim cyan")
        tags = T.own_default_tags(self.store, item_id)
        if tags:
            out.append("  " + " ".join("#" + x for x in tags), style="dim italic")
        idx = self.store.index
        n = sum(1 for nid in idx.walk() if idx.get(nid).type_id == item_id)
        out.append(f"  ({n})", style="dim")
        return out
