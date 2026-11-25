"""Helpers for driving the Textual app headlessly in tests."""

import asyncio
import copy
from collections.abc import Awaitable, Callable

from textual.keys import _character_to_key

from treenode.config import DEFAULTS, Config
from treenode.core.store import Store
from treenode.ui.app import TreenodeApp


class UI:
    def __init__(self, app: TreenodeApp, pilot):
        self.app = app
        self.pilot = pilot
        self.store: Store = app.store
        self.opened: list[str] = []
        self.copied: list[str] = []

    async def settle(self, n: int = 3) -> None:
        for _ in range(n):
            await self.pilot.pause()

    async def press(self, *keys: str) -> None:
        for k in keys:
            await self.pilot.press(k)
            await self.pilot.pause()
        await self.settle()

    async def type(self, text: str) -> None:
        for ch in text:
            await self.pilot.press(_character_to_key(ch) if len(ch) == 1 else ch)
        await self.settle()

    async def enter_text(self, text: str) -> None:
        """Type into the focused input and press enter."""
        await self.type(text)
        await self.press("enter")

    async def cmd(self, line: str) -> None:
        """Run a ':' command (fills the palette input directly; typing is
        exercised by other tests)."""
        await self.press("colon")
        inp = self.app.screen.query_one("#filter")
        inp.value = line
        inp.cursor_position = len(line)
        await self.settle()
        await self.press("enter")

    @property
    def screen(self):
        return self.app.screen

    @property
    def screen_name(self) -> str:
        return type(self.app.screen).__name__

    def visible(self) -> list[str]:
        """Visible tree rows as indented names (tree screen)."""
        tree = self.app.tree_screen.tree
        idx = self.store.index
        return ["  " * d + idx.get(i).name for i, d in tree.items]

    @property
    def cursor_name(self) -> str | None:
        cid = self.app.tree_screen.tree.cursor_id
        return None if cid is None else self.store.index.get(cid).name

    def node(self, name: str) -> int:
        idx = self.store.index
        hits = [i for i in idx.walk() if idx.get(i).name == name]
        assert len(hits) == 1, f"{name!r}: {hits}"
        return hits[0]

    @property
    def status(self) -> str:
        return self.app.screen.status.message

    def children(self, name: str | None) -> list[str]:
        idx = self.store.index
        parent = None if name is None else self.node(name)
        return [idx.get(c).name for c in idx.children(parent)]

    async def goto(self, name: str) -> None:
        self.app.tree_screen.goto(self.node(name), record=False)
        await self.settle()


def run_ui(store: Store, scenario: Callable[[UI], Awaitable[None]], *,
           size=(100, 30), editor: Callable[[str], str | None] | None = None,
           config: dict | None = None) -> None:
    async def main():
        cfg = Config(copy.deepcopy(DEFAULTS) | (config or {}))
        app = TreenodeApp(store, cfg, editor_hook=editor, raise_errors=True)
        async with app.run_test(size=size) as pilot:
            ui = UI(app, pilot)
            app.url_opener = ui.opened.append
            app.copy_to_system = ui.copied.append  # type: ignore[method-assign]
            await ui.settle()
            await scenario(ui)
    asyncio.run(main())
