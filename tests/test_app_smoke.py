import asyncio
import copy

from treenode.config import DEFAULTS, Config
from treenode.core import ops
from treenode.ui.app import TreenodeApp


def test_app_starts_on_tree(store):
    a = ops.create_node(store, "A")
    ops.create_node(store, "child", a)
    ops.create_node(store, "B")

    async def run():
        app = TreenodeApp(store, Config(copy.deepcopy(DEFAULTS)), raise_errors=True)
        async with app.run_test() as pilot:
            await pilot.pause()
            tree = app.screen.tree
            assert [store.index.get(i).name for i, _ in tree.items] == ["A", "B"]
            await pilot.press("l")
            assert [store.index.get(i).name for i, _ in tree.items] == ["A", "child", "B"]

    asyncio.run(run())
