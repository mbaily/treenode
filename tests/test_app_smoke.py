import asyncio

from textual.widgets import Tree

from treenode.config import Config, DEFAULTS
from treenode.core import ops
from treenode.ui.app import TreenodeApp


def test_app_shows_tree(store):
    a = ops.create_node(store, "A")
    ops.create_node(store, "child", a)
    ops.create_node(store, "B")

    async def run():
        app = TreenodeApp(store, Config(dict(DEFAULTS)))
        async with app.run_test() as pilot:
            tree = app.query_one(Tree)
            assert [str(n.label) for n in tree.root.children] == ["A", "B"]
            tree.root.children[0].expand()
            await pilot.pause()
            assert [str(n.label) for n in tree.root.children[0].children] == ["child"]

    asyncio.run(run())
