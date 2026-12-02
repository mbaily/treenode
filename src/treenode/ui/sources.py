"""Adapters exposing the node tree and the type tree to TreeView."""

from rich.style import Style
from rich.text import Text

from treenode.config import Config
from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core import versioning
from treenode.core.query import QueryError, parse_query, run_query, strip_query_prefix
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
        self.filter_query: str = ""
        self.filter_ids: list[int] = []
        self.filter_matches: set[int] = set()
        self.filter_ancestors: set[int] = set()
        self.filter_sorted: bool = False
        self._filter_root: int | None = None

    @property
    def filter_active(self) -> bool:
        return bool(self.filter_query)

    def clear_filter(self) -> None:
        self.filter_query = ""
        self.filter_ids = []
        self.filter_matches = set()
        self.filter_ancestors = set()
        self.filter_sorted = False
        self._filter_root = None

    def set_filter(self, query: str, root: int | None = None) -> int:
        """Set or clear the live hierarchical v2 tree filter. Raises QueryError on invalid syntax."""
        q = strip_query_prefix(query)
        if not q:
            self.clear_filter()
            return 0
        parsed = parse_query(q)
        idx = self.store.index
        ids = [i for i in run_query(self.store, q, root=root) if idx.is_live(i)]
        match_set = set(ids)
        ancestors: set[int] = set()
        is_sorted = bool(parsed.sorts)
        if not is_sorted:
            for nid in ids:
                for a in idx.ancestors(nid):
                    if a == root:
                        break
                    ancestors.add(a)
        self.filter_query = q
        self.filter_ids = ids
        self.filter_matches = match_set
        self.filter_ancestors = ancestors
        self.filter_sorted = is_sorted
        self._filter_root = root
        return len(ids)

    def recompute_filter(self, root: int | None = None) -> None:
        if not self.filter_query:
            return
        try:
            self.set_filter(self.filter_query, root=root)
        except QueryError:
            # e.g. a referenced type or node in `under:` was deleted while filter is active
            self.filter_ids = []
            self.filter_matches = set()
            self.filter_ancestors = set()
            self._filter_root = root

    def children(self, item_id: int | None) -> list[int]:
        if self.filter_active:
            if self.filter_sorted:
                return list(self.filter_ids) if item_id == self._filter_root else []
            vis = self.filter_matches | self.filter_ancestors
            return [c for c in self.store.index.children(item_id) if c in vis]
        return self.store.index.children(item_id)

    def has_children(self, item_id: int) -> bool:
        if self.filter_active:
            return bool(self.children(item_id))
        return self.store.index.has_children(item_id)

    def parent(self, item_id: int) -> int | None:
        return self.store.index.get(item_id).parent_id

    def exists(self, item_id: int) -> bool:
        return self.store.index.is_live(item_id)

    def expanded_ids(self) -> set[int]:
        self.types.clear()
        self.checkbox_cache.clear()
        if self.filter_active:
            if self.filter_sorted:
                return set()
            return set(self.filter_ancestors) | {
                i for i in self.filter_matches if self.has_children(i)
            }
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

    def set_expanded_many(self, item_ids: list[int], expanded: bool) -> None:
        if self.store.readonly:
            for i in item_ids:
                self._session[i] = expanded
        else:
            ops.set_expanded_many(self.store, item_ids, expanded)

    def label(self, item_id: int) -> Text:
        with self.store.read_snapshot():
            row = self.store.read_one("SELECT name, type_id, parent_id FROM node WHERE id = ?", (item_id,))
            if row is None:
                # The visible rows still belong to the older index until the next refresh.
                entry = self.store.index.entries.get(item_id)
                return Text(entry.name if entry else "", style="dim")
            return self._label(item_id, row["name"], row["type_id"], row["parent_id"])

    def _label(self, item_id: int, name: str, type_id: int, parent_id: int | None) -> Text:
        store = self.store
        icon, style, type_tags = self.types.get(type_id)
        is_context = self.filter_active and not self.filter_sorted and item_id not in self.filter_matches
        row_style = Style(dim=True) if is_context else style
        t = Text()
        boxes = ops.checkbox_states(store, item_id, self.checkbox_cache)
        t.append("  " * max(0, self.check_slots - len(boxes)))   # keep names aligned
        for _, state in boxes:
            if state == F.CANCELLED:
                t.append("☒ ", style="dim" if is_context else "bold red")
            elif state:
                t.append("☑ ", style="dim" if is_context else "bold green")
            else:
                t.append("☐ ", style="dim" if is_context else "")
        if icon:
            t.append(icon + " ", style=row_style)
        t.append(name, style=row_style)
        if self.filter_active and self.filter_sorted and parent_id is not None and store.index.is_live(parent_id):
            t.append(f"  ({store.index.path(parent_id)})", style="dim")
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
                    v = vals[d.id]
                    if d.kind is F.Kind.NODE_LINK:
                        shown = store.index.get(v).name if store.index.is_live(v) else f"#{v}"
                    else:
                        shown = F.format_value(
                            d.kind, v,
                            date_format=self.config["date_format"],
                            datetime_format=self.config["datetime_format"],
                        )
                    if "\n" in shown:
                        shown = shown.split("\n", 1)[0] + " …"
                    parts.append(f"{d.name}={shown}")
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
