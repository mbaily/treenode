"""Textual application. PLACEHOLDER: a read-only lazy tree view so the
scaffold runs end to end. The real screens (SPEC §7) come next."""

from textual.app import App, ComposeResult
from textual.widgets import Footer, Header, Tree
from textual.widgets.tree import TreeNode

from treenode.config import Config
from treenode.core.store import Store


class TreenodeApp(App[None]):
    TITLE = "treenode"
    BINDINGS = [("q", "quit", "Quit")]

    def __init__(self, store: Store, config: Config):
        super().__init__()
        self.store = store
        self.config = config
        self.theme = config["theme"]

    def compose(self) -> ComposeResult:
        yield Header()
        tree: Tree[int] = Tree(str(self.store.path or "memory"), id="tree")
        tree.show_root = False
        yield tree
        yield Footer()

    def on_mount(self) -> None:
        if self.store.readonly:
            self.sub_title = "read-only"
        tree = self.query_one("#tree", Tree)
        self._fill(tree.root, None)
        tree.root.expand()
        for w in self.config.warnings:
            self.notify(w, severity="warning")

    def _fill(self, parent: TreeNode[int], node_id: int | None) -> None:
        idx = self.store.index
        for cid in idx.children(node_id):
            parent.add(idx.get(cid).name, data=cid, allow_expand=idx.has_children(cid))

    def on_tree_node_expanded(self, event: Tree.NodeExpanded[int]) -> None:
        node = event.node
        if node.data is not None and not node.children:
            self._fill(node, node.data)
